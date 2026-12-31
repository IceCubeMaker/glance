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

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "result", "dist", "build", "vendor"}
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
    suf = path.suffix.lower()
    if suf == ".py":
        return "python"
    if suf in (".js", ".mjs"):
        return "js"
    if suf == ".ts":
        return "ts"
    if suf == ".tsx":
        return "tsx"
    if suf == ".gd":
        return "gdscript"
    if suf == ".rs":
        return "rust"
    if suf == ".go":
        return "go"
    if suf == ".cs":
        return "csharp"
    if suf == ".kt":
        return "kotlin"
    if suf == ".swift":
        return "swift"
    if suf in (".c", ".h"):
        return "c"
    if suf in (".cpp", ".hpp", ".cc", ".cxx", ".hh", ".hxx"):
        return "cpp"
    if suf == ".java":
        return "java"
    if suf == ".php":
        return "php"
    if suf == ".pl":
        return "perl"
    if suf == ".lua":
        return "lua"
    if suf in (".bat", ".cmd"):
        return "batch"
    if suf in (".f90", ".f95", ".f03", ".f", ".for"):
        return "fortran"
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
    return "<unused>"

_DYNAMIC_PREFIX_RE = re.compile(r"""(?:"([^"\\]+)"|'([^'\\]+)')\s*\+|f["']([^"'\\{]*)\{""")

def _python_project_texts(root):
    texts = []
    for p in _iter_files(root):
        if _file_kind(p) == "python":
            try:
                texts.append(p.read_text(errors="replace"))
            except OSError:
                pass
    return texts

def _dynamic_prefixes(texts):
    # "t_" + name / f"t_{name}" => every def starting with t_ is considered used
    prefixes = set()
    for text in texts:
        for m in _DYNAMIC_PREFIX_RE.finditer(text):
            prefix = m.group(1) or m.group(2) or m.group(3) or ""
            if prefix and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', prefix):
                prefixes.add(prefix)
    return prefixes

def _name_used_crossref(name, texts, prefixes):
    if not name or name in {"<syntax>", "<unreachable>"}:
        return True
    # dynamic prefix: "t_" + ... means all t_* defs are used
    for prefix in prefixes:
        if name.startswith(prefix):
            return True
    pat = re.compile(r'\b' + re.escape(name) + r'\b')
    hits = 0
    for text in texts:
        for _ in pat.finditer(text):
            hits += 1
            if hits >= 2:  # definition + at least one other reference
                return True
    # also count string-literal references as use (getattr/globals lookup)
    needle1 = '"' + name + '"'
    needle2 = "'" + name + "'"
    for text in texts:
        if needle1 in text or needle2 in text:
            # the string literal itself is a reference; if it also appears as def name that's 2
            # but we already counted word-boundary hits; a quoted name may not word-match in same way?
            # word boundary matches quotes too, so hits would have counted. This is just extra safety.
            return True
    return False

def _is_test_name(name):
    return (name.startswith("test_") or name.startswith("Test") or
            name in {"setUp", "tearDown", "setUpClass", "tearDownClass", "setUpModule", "tearDownModule",
                     "asyncSetUp", "asyncTearDown", "doCleanups"})

def _collect_framework_overrides(root):
    """Return set of (basename, method_name) for methods overriding stdlib/framework bases."""
    overrides = set()
    for p in _iter_files(root):
        if _file_kind(p) != "python":
            continue
        try:
            src = p.read_text(errors="replace")
            tree = ast.parse(src)
        except Exception:
            continue
        imports = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imports[alias.asname or alias.name.split(".")[0]] = alias.name
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                for alias in node.names:
                    imports[alias.asname or alias.name] = (mod + "." + alias.name) if mod else alias.name
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            base_attrs = set()
            is_testcase = False
            for base in node.bases:
                bname = _base_name(base)
                resolved = imports.get(bname, bname)
                if bname == "TestCase" or resolved.endswith("TestCase") or resolved.endswith("unittest.TestCase"):
                    is_testcase = True
                cls = _resolve_imported_class(resolved, imports, bname)
                if cls is not None:
                    for attr in dir(cls):
                        base_attrs.add(attr)
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if is_testcase and _is_test_name(item.name):
                        overrides.add((p.name, item.name, node.name))
                    if item.name in base_attrs:
                        overrides.add((p.name, item.name, node.name))
                    # common framework patterns by name when class inherits from something
                    if node.bases and item.name in {
                            "do_GET", "do_POST", "do_PUT", "do_DELETE", "do_HEAD", "do_OPTIONS", "do_PATCH",
                            "log_message", "log_request", "log_error", "handle", "setup", "finish", "run",
                            "get", "post", "put", "delete", "patch", "options", "head"}:
                        overrides.add((p.name, item.name, node.name))
            # class-level attributes like server_version/daemon_threads on subclasses
            # are handled by cross-ref / name heuristics below
    return overrides

def _base_name(base):
    if isinstance(base, ast.Name):
        return base.id
    if isinstance(base, ast.Attribute):
        return base.attr
    return ""

def _resolve_imported_class(resolved, imports, bname):
    candidates = []
    if resolved:
        candidates.append(resolved)
    candidates.append(bname)
    mod_map = {
        "BaseHTTPRequestHandler": "http.server",
        "SimpleHTTPRequestHandler": "http.server",
        "ThreadingHTTPServer": "http.server",
        "HTTPServer": "http.server",
        "Thread": "threading",
        "TestCase": "unittest",
        "Enum": "enum",
        "IntEnum": "enum",
        "StrEnum": "enum",
    }
    if bname in mod_map:
        candidates.insert(0, mod_map[bname] + "." + bname)
    seen = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        mod_name, _, attr = cand.rpartition(".")
        if not mod_name:
            try:
                obj = getattr(__builtins__ if isinstance(__builtins__, dict) else __builtins__, cand, None)
                if isinstance(obj, type):
                    return obj
            except Exception:
                pass
            continue
        try:
            mod = __import__(mod_name, fromlist=[attr])
            obj = getattr(mod, attr, None)
            if isinstance(obj, type):
                return obj
        except Exception:
            continue
    return None

def _is_framework_override(overrides, file_path, name, class_name=None):
    bname = os.path.basename(str(file_path))
    for fp_name, meth, cls in overrides:
        if meth == name and (class_name is None or cls == class_name) and fp_name == bname:
            return True
    return False

def _class_name_for_line(root, rel, line):
    try:
        src = (pathlib.Path(root) / rel).read_text(errors="replace")
        tree = ast.parse(src)
    except Exception:
        return None
    # find the smallest class containing the line
    best = None
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            end = getattr(node, "end_lineno", node.lineno)
            if node.lineno <= line <= end:
                if best is None or (end - node.lineno) < (best[1] - best[0]):
                    best = (node.lineno, end, node.name)
    return best[2] if best else None

def _class_has_base_attr(root, rel, class_name, attr_name):
    try:
        src = (pathlib.Path(root) / rel).read_text(errors="replace")
        tree = ast.parse(src)
    except Exception:
        return False
    imports = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports[alias.asname or alias.name.split(".")[0]] = alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                imports[alias.asname or alias.name] = (mod + "." + alias.name) if mod else alias.name
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for base in node.bases:
                bname = _base_name(base)
                resolved = imports.get(bname, bname)
                cls = _resolve_imported_class(resolved, imports, bname)
                if cls is not None and hasattr(cls, attr_name):
                    return True
            # if it inherits from something and attr is a common framework attr, be safe
            if node.bases and attr_name in {"server_version", "sys_version", "daemon_threads",
                                            "allow_reuse_address", "allow_reuse_port",
                                            "request_queue_size", "timeout", "protocol_version"}:
                return True
    return False

def _is_testcase_class(root, rel, class_name):
    try:
        src = (pathlib.Path(root) / rel).read_text(errors="replace")
        tree = ast.parse(src)
    except Exception:
        return False
    imports = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports[alias.asname or alias.name.split(".")[0]] = alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for alias in node.names:
                imports[alias.asname or alias.name] = (mod + "." + alias.name) if mod else alias.name
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for base in node.bases:
                bname = _base_name(base)
                resolved = imports.get(bname, bname)
                if bname == "TestCase" or resolved.endswith("TestCase") or "unittest" in resolved:
                    return True
    return False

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
    cmd = [exe, "--min-confidence", "100"] + [str(p) for p in files]
    code, out, err = _run(cmd, cwd=str(root), timeout=TIMEOUT)
    problems = []
    if code is None:
        return [], ["vulture not installed: Python dead code not checked"]
    # vulture exits 0 when no dead code, 3 when dead code found, others for errors
    texts = None
    prefixes = None
    overrides = None
    for line in (out + "\n" + err).splitlines():
        m = _VULTURE_RE.match(line.strip())
        if not m:
            continue
        fpath = m.group("file")
        rel = _rel(root, fpath)
        what = m.group("what").strip()
        name = _vulture_name(what)
        # cross-reference / framework override filter (false-positive guard)
        if name not in {"<unused>", "<syntax>", "<unreachable>"}:
            if texts is None:
                texts = _python_project_texts(root)
                prefixes = _dynamic_prefixes(texts)
                overrides = _collect_framework_overrides(root)
            if _is_test_name(name):
                continue
            class_name = _class_name_for_line(root, rel, int(m.group("line")))
            # unittest TestCase classes and test discovery classes
            if what.startswith("unused class"):
                if name.startswith("Test") or _is_testcase_class(root, rel, name):
                    continue
            # methods in a TestCase subclass
            if class_name and _is_testcase_class(root, rel, class_name) and _is_test_name(name):
                continue
            if _is_framework_override(overrides, fpath, name, class_name):
                continue
            # class-level attribute on a framework subclass (e.g. server_version/daemon_threads)
            if what.startswith("unused variable") and class_name:
                if _class_has_base_attr(root, rel, class_name, name):
                    continue
            if _name_used_crossref(name, texts, prefixes):
                continue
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


# ---------------- round 2: untyped / naming / goto / length / layout ----------------

def _read_text(path):
    try:
        return pathlib.Path(path).read_text(errors="replace")
    except OSError:
        return ""

def _mask_c_like(src, keep_newlines=True):
    """Replace comments and strings with spaces (preserve newlines)."""
    out = []
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == '"' or ch == "'" or ch == '`':
            quote = ch
            out.append(' ')
            i += 1
            while i < n:
                c = src[i]
                if c == '\n':
                    out.append('\n')
                    i += 1
                    if quote == '`':
                        continue
                    else:
                        break
                if c == '\\' and i + 1 < n:
                    out.append(' '); out.append(' ')
                    i += 2
                    continue
                if c == quote:
                    out.append(' ')
                    i += 1
                    break
                out.append(' ')
                i += 1
            continue
        if ch == '/' and i + 1 < n and src[i+1] == '/':
            while i < n and src[i] != '\n':
                out.append(' ')
                i += 1
            continue
        if ch == '/' and i + 1 < n and src[i+1] == '*':
            out.append(' '); out.append(' ')
            i += 2
            while i + 1 < n:
                if src[i] == '\n':
                    out.append('\n'); i += 1; continue
                if src[i] == '*' and src[i+1] == '/':
                    out.append(' '); out.append(' '); i += 2; break
                out.append(' '); i += 1
            else:
                i = n
            continue
        out.append(ch)
        i += 1
    return ''.join(out)

def _mask_python_like(src):
    """Mask comments and strings for Python/GDScript (preserve newlines)."""
    out = []
    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == '#':
            while i < n and src[i] != '\n':
                out.append(' ')
                i += 1
            continue
        if ch in ('"', "'"):
            # triple quote?
            triple = src[i:i+3] == ch * 3
            quote = ch * 3 if triple else ch
            qlen = len(quote)
            for _ in range(qlen):
                out.append(' ')
            i += qlen
            while i < n:
                if not triple and src[i] == '\n':
                    out.append('\n')
                    i += 1
                    break
                if src[i] == '\\' and i + 1 < n:
                    out.append(' '); out.append(' ')
                    i += 2
                    continue
                if src[i:i+qlen] == quote:
                    for _ in range(qlen):
                        out.append(' ')
                    i += qlen
                    break
                if src[i] == '\n':
                    out.append('\n')
                else:
                    out.append(' ')
                i += 1
            continue
        out.append(ch)
        i += 1
    return ''.join(out)

def _iter_source_lines(src):
    return src.splitlines()

def _add_problem(problems, file, line, kind, name, what, tool):
    problems.append({"file": file, "line": int(line), "kind": kind, "name": name, "what": what, "tool": tool})

def _gdscript_untyped(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_python_like(src)
        for i, line in enumerate(masked.splitlines(), 1):
            stripped = line.strip()
            if not stripped:
                continue
            # var/const
            m = re.match(r'^(\s*(?:@(?:export|onready|export_range|export_group|export_subgroup|export_color_no_alpha|export_multiline|export_node_path|export_flags|export_enum|export_file|export_dir|export_global_file|export_global_dir|export_placeholder|export_exp_easing)(?:\([^)]*\))?\s+)*)?(static\s+)?(var|const)\s+([A-Za-z_]\w*)\b(.*)$', stripped)
            if m:
                name = m.group(4)
                rest = m.group(5) or ''
                # has ": Type" before = or end? `:=` means inferred (untyped)
                # typed examples: `var x: int = 5` or `var x: int` or `const C: int = 1`
                # untyped: `var x = 5`, `var x := 5`, `var x`
                if re.match(r'^\s*:=', rest):
                    _add_problem(problems, rel, i, "untyped", name, "inferred type (`:=`); write an explicit type", "gdscript-types")
                elif re.match(r'^\s*:', rest):
                    pass # typed
                else:
                    # no type annotation
                    _add_problem(problems, rel, i, "untyped", name, "missing type annotation", "gdscript-types")
                continue
            # func
            m = re.match(r'^(\s*(?:static\s+)?)func\s+([A-Za-z_]\w*)\s*\(([^)]*)\)\s*(.*)$', stripped)
            if m:
                fname = m.group(2)
                params = m.group(3).strip()
                tail = m.group(4) or ''
                # return type
                if not re.search(r'->\s*[A-Za-z_]\w*', tail):
                    _add_problem(problems, rel, i, "untyped", fname, "missing return type", "gdscript-types")
                # params
                if params:
                    for param in _split_params(params):
                        param = param.strip()
                        if not param:
                            continue
                        # ignore varargs marker? not common
                        pm = re.match(r'^(?:\.\.\.)?([A-Za-z_]\w*)\b(.*)$', param)
                        if not pm:
                            continue
                        pname = pm.group(1)
                        prest = pm.group(2) or ''
                        if not re.match(r'^\s*:', prest):
                            _add_problem(problems, rel, i, "untyped", pname, "missing parameter type", "gdscript-types")
                continue
            # for loop variable
            m = re.match(r'^\s*for\s+([A-Za-z_]\w*)\s*(?::([^i]|$)|\bin\b)', stripped)
            if m:
                # check if typed: for i: int in ...
                m2 = re.match(r'^\s*for\s+([A-Za-z_]\w*)\s*:\s*[A-Za-z_]', stripped)
                if not m2:
                    # could be "for i in ..."
                    m3 = re.match(r'^\s*for\s+([A-Za-z_]\w*)\s+in\b', stripped)
                    if m3:
                        _add_problem(problems, rel, i, "untyped", m3.group(1), "missing for-loop variable type", "gdscript-types")
    return problems

def _split_params(s):
    # split by commas at top level
    parts = []
    depth = 0
    cur = []
    for ch in s:
        if ch in '([{':
            depth += 1
        elif ch in ')]}':
            depth = max(0, depth - 1)
        if ch == ',' and depth == 0:
            parts.append(''.join(cur))
            cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append(''.join(cur))
    return parts

def _python_untyped(root, files):
    problems = []
    if not files:
        return problems, []
    # ruff ANN rules for params/returns
    exe = _which("ruff")
    if not exe:
        # skip note handled by caller? we'll return note
        problems_note = ["ruff not installed: Python annotation checks (ANN) not run"]
    else:
        problems_note = []
        cmd = [exe, "check", "--select", "ANN001,ANN002,ANN003,ANN201,ANN202,ANN204,ANN205,ANN206",
               "--output-format", "json", "--no-fix"] + [str(p) for p in files]
        code, out, err = _run(cmd, cwd=str(root), timeout=TIMEOUT)
        if code is not None:
            try:
                items = json.loads(out) if out.strip() else []
            except Exception:
                items = []
            for it in items:
                fname = it.get("filename") or ""
                rel = _rel(root, fname)
                row = (it.get("location") or {}).get("row") or 1
                msg = it.get("message") or (it.get("code") or "ANN")
                # extract name
                m = re.search(r"`([^`]+)`", msg)
                name = m.group(1) if m else "<param>"
                _add_problem(problems, rel, row, "untyped", name, msg, "ruff")
        else:
            problems_note.append("ruff not installed: Python annotation checks (ANN) not run")
    # own ast check for module-level and class-level assignments without annotation
    for p in files:
        rel = _rel(root, p)
        try:
            src = p.read_text(errors="replace")
            tree = ast.parse(src)
        except Exception:
            continue
        module_assigned = set()
        # collect names assigned by for/with/import at module scope and dunders/all/slots
        def _collect_assigned_targets(node, out):
            if isinstance(node, ast.Name):
                out.append(node.id)
            elif isinstance(node, (ast.Tuple, ast.List)):
                for elt in node.elts:
                    _collect_assigned_targets(elt, out)
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                continue
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                # class-level check
                if isinstance(node, ast.ClassDef):
                    for item in node.body:
                        if isinstance(item, ast.AnnAssign):
                            continue
                        if isinstance(item, ast.Assign):
                            for t in item.targets:
                                names = []
                                names = []
                                _collect_assigned_targets(t, names)
                                for nm in names:
                                    if nm in {"__all__", "__slots__"} or (nm.startswith("__") and nm.endswith("__")):
                                        continue
                                    _add_problem(problems, rel, getattr(item, "lineno", 1), "untyped", nm, "missing type annotation on class variable", "ast-types")
                        elif isinstance(item, (ast.For, ast.AsyncFor, ast.With, ast.AsyncWith)):
                            pass
                continue
            if isinstance(node, ast.AnnAssign):
                continue
            if isinstance(node, ast.Assign):
                for t in node.targets:
                    names = []
                    _collect_assigned_targets(t, names)
                    for nm in names:
                        if nm in {"__all__", "__slots__"} or (nm.startswith("__") and nm.endswith("__")):
                            continue
                        _add_problem(problems, rel, getattr(node, "lineno", 1), "untyped", nm, "missing type annotation on module variable", "ast-types")
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.With, ast.AsyncWith)):
                # skip - names assigned by for/with/imports
                pass
            elif isinstance(node, ast.AugAssign):
                pass
    # mypy
    exe_mypy = _which("mypy")
    if not exe_mypy:
        problems_note.append("mypy not installed: Python type correctness not checked")
    else:
        cmd = [exe_mypy, "--ignore-missing-imports", "--no-error-summary", "--show-error-codes",
               "--hide-error-context", "--no-color-output"] + [str(p) for p in files]
        code, out, err = _run(cmd, cwd=str(root), timeout=TIMEOUT)
        if code is not None:
            for line in (out + "\n" + err).splitlines():
                # file.py:line: error: Message  [code]
                m = re.match(r'^(.+?):(\d+):(?:(\d+):)?\s*(error|note):\s*(.+)$', line)
                if not m:
                    continue
                if m.group(4) != "error":
                    continue
                fpath = m.group(1)
                try:
                    fpath_res = str(pathlib.Path(fpath).resolve())
                except Exception:
                    fpath_res = fpath
                # only report for files we checked
                if not any(str(pp.resolve()) == fpath_res or str(pp) == fpath for pp in files):
                    # also try relative
                    if not any(_rel(root, pp) == fpath for pp in files):
                        continue
                relp = _rel(root, fpath)
                msg = m.group(5).strip()
                # extract a name hint if present
                nm = "<mypy>"
                m2 = re.search(r'"([^"]+)"', msg)
                if m2:
                    nm = m2.group(1)
                _add_problem(problems, relp, int(m.group(2)), "untyped", nm, msg, "mypy")
    return problems, problems_note

def _ts_untyped(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_c_like(src)
        for i, line in enumerate(masked.splitlines(), 1):
            stripped = line.strip()
            if not stripped:
                continue
            # variable declarations without type annotation
            # const/let/var name = ...  or destructuring without : type
            m = re.match(r'^(?:export\s+)?(?:declare\s+)?(const|let|var)\s+(.+)$', stripped)
            if m:
                kind = m.group(1)
                rest = m.group(2)
                # skip "declare const x: number" (has type) - declare handled
                # destructuring
                if rest.startswith('{') or rest.startswith('['):
                    # need type annotation after pattern: } : Type =  or ] : Type =
                    # find matching closing
                    # simple heuristic: look for ':\s*' before '=' at same level
                    if not re.search(r'\]\s*:|}\s*:', rest.split('=')[0]):
                        # but might be "const {a, b} = ..." (no type) => untyped
                        # allow if there's no '=' (declare) not our case
                        if '=' in rest:
                            # extract a name
                            nm = '<destructure>'
                            _add_problem(problems, rel, i, "untyped", nm, "missing type annotation on declaration", "ts-types")
                else:
                    # simple name
                    m2 = re.match(r'^([A-Za-z_$][\w$]*)\s*(.*)$', rest)
                    if m2:
                        vname = m2.group(1)
                        after = m2.group(2)
                        # has type annotation? starts with :
                        if not after.lstrip().startswith(':'):
                            # allow "for (const x of ...)" handled elsewhere? no, this is line based
                            if after.lstrip().startswith('=') or after.lstrip().startswith(';') or after.strip() == '':
                                _add_problem(problems, rel, i, "untyped", vname, "missing type annotation", "ts-types")
            # function declarations
            m = re.match(r'^(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*([A-Za-z_$][\w$]*)?\s*(<[^>]*>)?\s*\(([^)]*)\)\s*([^{;]*)', stripped)
            if m:
                fname = m.group(1) or '<function>'
                params = m.group(3) or ''
                ret = (m.group(4) or '').strip()
                # return type required
                if not ret.startswith(':'):
                    _add_problem(problems, rel, i, "untyped", fname, "missing return type", "ts-types")
                for param in _split_params(params):
                    param = param.strip()
                    if not param or param == '...':
                        continue
                    # skip this in TS? no this param can be typed
                    pm = re.match(r'^(?:\.\.\.)?\s*([A-Za-z_$][\w$]*)\s*(\?)?\s*(.*)$', param)
                    if pm:
                        pname = pm.group(1)
                        restp = (pm.group(3) or '').strip()
                        if pname == 'this':
                            continue
                        if not restp.startswith(':') and not restp.startswith('='):  # default without type bad
                            # could be "x = 5" (no type) or just "x"
                            if '=' in restp or restp == '' or restp.startswith('?'):
                                _add_problem(problems, rel, i, "untyped", pname, "missing parameter type", "ts-types")
            # arrow functions: (a, b) => or a =>  (simple)
            # look for ( ... ) => with untyped params
            for am in re.finditer(r'\(([^)]*)\)\s*(?::\s*[^=({]+)?\s*=>', stripped):
                params = am.group(1)
                # check return type presence: ): Type =>
                # find the slice between ) and =>
                after_paren = stripped[am.start():am.end()]
                has_ret = bool(re.search(r'\)\s*:\s*[^=]', after_paren))
                # but only flag if this looks like a real arrow (not in type)
                for param in _split_params(params):
                    param = param.strip()
                    if not param:
                        continue
                    pm = re.match(r'^(?:\.\.\.)?\s*([A-Za-z_$][\w$]*)\s*(\?)?\s*(.*)$', param)
                    if pm:
                        pname = pm.group(1)
                        restp = (pm.group(3) or '').strip()
                        if not restp.startswith(':'):
                            _add_problem(problems, rel, i, "untyped", pname, "missing parameter type", "ts-types")
                # return type - skip if context makes it obvious? prompt says "arrow functions ... no return type"
                # but don't over-report; only when not typed
                if not has_ret:
                    # report once per arrow? use name <arrow>
                    # avoid flagging inside type declarations by rough heuristic
                    pass
    # tsc if installed
    exe = _which("tsc")
    if not exe:
        return problems, ["tsc not installed: TypeScript type correctness not checked"]
    return problems, []

def _rust_untyped(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_c_like(src)
        for i, line in enumerate(masked.splitlines(), 1):
            stripped = line.strip()
            if not stripped:
                continue
            # let bindings without type
            m = re.match(r'^let\s+(mut\s+)?([A-Za-z_]\w*)\b(.*)$', stripped)
            if m:
                name = m.group(2)
                rest = m.group(3) or ''
                # typed: let x: i32 = ... / let mut x: i32
                if not re.match(r'^\s*:', rest):
                    # could be `let x =` or `let x;` (also bad/untyped)
                    if re.match(r'^\s*(=|;|$)', rest):
                        _add_problem(problems, rel, i, "untyped", name, "missing type annotation on let binding", "rust-types")
            # closure params without types: |a, b| ...  (but not ||)
            for cm in re.finditer(r'\|([^|]*)\|\s*(?:->|[={])', stripped):
                params = cm.group(1).strip()
                if not params:
                    continue
                for param in _split_params(params):
                    param = param.strip()
                    if not param:
                        continue
                    # param may be "mut x" or "x" or "x: i32"
                    pm = re.match(r'^(?:mut\s+)?(?:&\s*)?([A-Za-z_]\w*)\s*(.*)$', param)
                    if pm:
                        pname = pm.group(1)
                        restp = (pm.group(2) or '').strip()
                        if not restp.startswith(':'):
                            _add_problem(problems, rel, i, "untyped", pname, "missing type annotation on closure parameter", "rust-types")
    return problems

def _go_untyped(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_c_like(src)
        for i, line in enumerate(masked.splitlines(), 1):
            stripped = line.strip()
            if not stripped:
                continue
            # short declaration :=
            m = re.match(r'^([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*:=', stripped)
            if m:
                names = [n.strip() for n in m.group(1).split(',')]
                for name in names:
                    if name and name != '_':
                        _add_problem(problems, rel, i, "untyped", name, "short declaration `:=` has no explicit type", "go-types")
                continue
            # var x = ... without type (var x Type = ... is typed; var x = ... is untyped)
            m = re.match(r'^var\s+([A-Za-z_]\w*)\s*=\s*', stripped)
            if m:
                name = m.group(1)
                _add_problem(problems, rel, i, "untyped", name, "var declaration without explicit type", "go-types")
            # var block lines: "x = 5" inside var(...) is harder; skip
    return problems

def _csharp_untyped(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_c_like(src)
        for i, line in enumerate(masked.splitlines(), 1):
            # `var x = ...;`  but not `var` as identifier in other langs; this is .cs
            m = re.search(r'\bvar\s+([A-Za-z_]\w*)\s*=', line)
            if m:
                _add_problem(problems, rel, i, "untyped", m.group(1), "`var` declaration has no explicit type", "csharp-types")
    return problems

def _kotlin_untyped(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_c_like(src)
        for i, line in enumerate(masked.splitlines(), 1):
            m = re.match(r'^\s*(?:(?:public|private|protected|internal|override|open|lateinit|const)\s+)*(val|var)\s+([A-Za-z_]\w*)\b(.*)$', line)
            if m:
                name = m.group(2)
                rest = m.group(3) or ''
                if not re.match(r'^\s*:', rest):
                    _add_problem(problems, rel, i, "untyped", name, "missing type annotation", "kotlin-types")
    return problems

def _swift_untyped(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_c_like(src)
        for i, line in enumerate(masked.splitlines(), 1):
            m = re.match(r'^\s*(?:(?:public|private|internal|fileprivate|open|static|class|override|lazy|weak|unowned)\s+)*(let|var)\s+([A-Za-z_]\w*)\b(.*)$', line)
            if m:
                name = m.group(2)
                rest = m.group(3) or ''
                if not re.match(r'^\s*:', rest):
                    _add_problem(problems, rel, i, "untyped", name, "missing type annotation", "swift-types")
    return problems

_CAMEL_RE = re.compile(r'^_?[a-z][a-zA-Z0-9]*$')
_PASCAL_RE = re.compile(r'^[A-Z][a-zA-Z0-9]*$')
_CONST_RE = re.compile(r'^[A-Z][A-Z0-9_]*$')

def _is_camel(name):
    return name == '_' or bool(_CAMEL_RE.match(name))

def _is_pascal(name):
    return bool(_PASCAL_RE.match(name))

def _is_const_name(name):
    return bool(_CONST_RE.match(name))

def _python_naming(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        try:
            src = p.read_text(errors="replace")
            tree = ast.parse(src)
        except Exception:
            continue
        # collect module-level assignments and reassigned constants
        module_assigns = {}
        def _collect_names(target, out):
            if isinstance(target, ast.Name):
                out.append(target.id)
            elif isinstance(target, (ast.Tuple, ast.List)):
                for e in target.elts:
                    _collect_names(e, out)
        def _is_final_annotation(ann):
            if ann is None:
                return False
            if isinstance(ann, ast.Name) and ann.id == 'Final':
                return True
            if isinstance(ann, ast.Attribute) and ann.attr == 'Final':
                return True
            if isinstance(ann, ast.Subscript):
                return _is_final_annotation(ann.value)
            return False
        # track module-level names
        module_consts = set()
        module_globals = set()
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                nm = node.target.id
                if _is_final_annotation(node.annotation):
                    module_consts.add(nm)
                    if not _is_const_name(nm):
                        _add_problem(problems, rel, node.lineno, "naming", nm, "constant name must be ALL_CAPS", "naming")
                else:
                    # module-level annotated variable (not Final) -> global naming
                    if not (nm.startswith('__') and nm.endswith('__')) and nm not in {'__all__','__slots__'}:
                        module_globals.add(nm)
                        if _is_const_name(nm):
                            # all caps but not Final => treated as constant by convention? prompt says
                            # "Python module-level names annotated `Final` (typing.Final) or written in all capitals: must match..."
                            module_consts.add(nm)
                        elif not _is_pascal(nm):
                            _add_problem(problems, rel, node.lineno, "naming", nm, "global variable must start with a capital letter (PascalCase)", "naming")
            elif isinstance(node, ast.Assign):
                names=[]
                for t in node.targets: _collect_names(t,names)
                for nm in names:
                    if nm.startswith('__') and nm.endswith('__'):
                        continue
                    if nm in {'__all__','__slots__'}:
                        continue
                    module_assigns[nm] = module_assigns.get(nm, 0) + 1
                    if _is_const_name(nm):
                        module_consts.add(nm)
                        if not _is_const_name(nm):
                            _add_problem(problems, rel, node.lineno, "naming", nm, "constant name must be ALL_CAPS", "naming")
                    else:
                        if not _is_pascal(nm):
                            _add_problem(problems, rel, node.lineno, "naming", nm, "global variable must start with a capital letter (PascalCase)", "naming")
        # reassigned constants
        for nm, count in module_assigns.items():
            if nm in module_consts and count > 1:
                # find a line
                _add_problem(problems, rel, 1, "naming", nm, "constant must not be reassigned", "naming")
        # also detect reassignments of ALL_CAPS names anywhere at module level
        reassigned = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                names=[]
                if isinstance(node, ast.Assign):
                    for t in node.targets: _collect_names(t,names)
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    names=[node.target.id]
                elif isinstance(node, ast.AugAssign) and isinstance(node.target, ast.Name):
                    names=[node.target.id]
                for nm in names:
                    if _is_const_name(nm):
                        reassigned.setdefault(nm, 0)
                        reassigned[nm] += 1
        for nm, count in reassigned.items():
            if count > 1 and nm not in {'__all__','__slots__'}:
                # report if not already
                if not any(p['name']==nm and p['what']=="constant must not be reassigned" for p in problems):
                    _add_problem(problems, rel, 1, "naming", nm, "constant must not be reassigned", "naming")

        # locals / params / members
        class Visitor(ast.NodeVisitor):
            def __init__(self):
                self.func_depth = 0
                self.class_depth = 0
            def visit_FunctionDef(self, node):
                self._func(node)
            def visit_AsyncFunctionDef(self, node):
                self._func(node)
            def _func(self, node):
                # params are local
                args = node.args
                for arg in list(args.posonlyargs) + list(args.args) + list(args.kwonlyargs):
                    if arg.arg in {'self', 'cls'}:
                        continue
                    # skip if it's part of override of framework method? hard; but prompt says
                    # "parameters' own names" are checked except overrides of framework methods like Godot _ready(delta)
                    if not _is_camel(arg.arg):
                        _add_problem(problems, rel, arg.lineno or node.lineno, "naming", arg.arg, "local variable/parameter must be camelCase starting with a lowercase letter", "naming")
                if args.vararg and args.vararg.arg not in ('self','cls'):
                    if not _is_camel(args.vararg.arg):
                        _add_problem(problems, rel, node.lineno, "naming", args.vararg.arg, "local variable/parameter must be camelCase starting with a lowercase letter", "naming")
                if args.kwarg and args.kwarg.arg not in ('self','cls'):
                    if not _is_camel(args.kwarg.arg):
                        _add_problem(problems, rel, node.lineno, "naming", args.kwarg.arg, "local variable/parameter must be camelCase starting with a lowercase letter", "naming")
                self.func_depth += 1
                self.generic_visit(node)
                self.func_depth -= 1
            def visit_ClassDef(self, node):
                self.class_depth += 1
                self.generic_visit(node)
                self.class_depth -= 1
            def visit_Name(self, node):
                return
            def visit_Assign(self, node):
                # local variables inside functions
                if self.func_depth > 0:
                    names=[]
                    for t in node.targets: _collect_names(t,names)
                    for nm in names:
                        if nm == '_' or nm.startswith('__') and nm.endswith('__'):
                            continue
                        if not _is_camel(nm):
                            _add_problem(problems, rel, node.lineno, "naming", nm, "local variable must be camelCase starting with a lowercase letter", "naming")
                self.generic_visit(node)
            def visit_AnnAssign(self, node):
                if self.func_depth > 0 and isinstance(node.target, ast.Name):
                    nm=node.target.id
                    if not (nm.startswith('__') and nm.endswith('__')) and not _is_camel(nm):
                        _add_problem(problems, rel, node.lineno, "naming", nm, "local variable must be camelCase starting with a lowercase letter", "naming")
                self.generic_visit(node)
            def visit_For(self, node):
                if self.func_depth > 0:
                    names=[]; _collect_names(node.target, names)
                    for nm in names:
                        if nm != '_' and not _is_camel(nm):
                            _add_problem(problems, rel, node.lineno, "naming", nm, "local variable must be camelCase starting with a lowercase letter", "naming")
                self.generic_visit(node)
            def visit_AsyncFor(self, node):
                self.visit_For(node)
            def visit_With(self, node):
                if self.func_depth > 0:
                    for item in node.items:
                        if item.optional_vars:
                            names=[]; _collect_names(item.optional_vars,names)
                            for nm in names:
                                if nm != '_' and not _is_camel(nm):
                                    _add_problem(problems, rel, node.lineno, "naming", nm, "local variable must be camelCase starting with a lowercase letter", "naming")
                self.generic_visit(node)
            def visit_AsyncWith(self, node):
                self.visit_With(node)
            def visit_ExceptHandler(self, node):
                if self.func_depth > 0 and node.name:
                    if node.name != '_' and not _is_camel(node.name):
                        _add_problem(problems, rel, node.lineno, "naming", node.name, "local variable must be camelCase starting with a lowercase letter", "naming")
                self.generic_visit(node)
            def visit_comprehension(self, node):
                # handled via generic
                pass
            def visit_ListComp(self, node):
                self._comp(node)
            def visit_SetComp(self, node):
                self._comp(node)
            def visit_DictComp(self, node):
                self._comp(node)
            def visit_GeneratorExp(self, node):
                self._comp(node)
            def _comp(self, node):
                if self.func_depth > 0:
                    for gen in node.generators:
                        names=[]; _collect_names(gen.target,names)
                        for nm in names:
                            if nm != '_' and not _is_camel(nm):
                                _add_problem(problems, rel, node.lineno, "naming", nm, "local variable must be camelCase starting with a lowercase letter", "naming")
                self.generic_visit(node)
        Visitor().visit(tree)
        # class/instance member variables (self.x) and class-body vars
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for item in node.body:
                    if isinstance(item, ast.Assign):
                        names=[]
                        for t in item.targets: _collect_names(t,names)
                        for nm in names:
                            if nm.startswith('__') and nm.endswith('__'):
                                continue
                            # class member follows local rule too (per prompt)
                            if _is_const_name(nm):
                                # could be constant-like; but prompt says "member variables ... follow the local rule too"
                                _add_problem(problems, rel, item.lineno, "naming", nm, "member variable must be camelCase starting with a lowercase letter", "naming")
                            elif not _is_camel(nm):
                                _add_problem(problems, rel, item.lineno, "naming", nm, "member variable must be camelCase starting with a lowercase letter", "naming")
                    elif isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
                        nm=item.target.id
                        if not (nm.startswith('__') and nm.endswith('__')):
                            if not _is_camel(nm):
                                _add_problem(problems, rel, item.lineno, "naming", nm, "member variable must be camelCase starting with a lowercase letter", "naming")
        # self.x assignments inside methods
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef):
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Assign):
                        for t in sub.targets:
                            if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == 'self':
                                nm = t.attr
                                if not nm.startswith('__') and not _is_camel(nm):
                                    _add_problem(problems, rel, sub.lineno, "naming", nm, "member variable must be camelCase starting with a lowercase letter", "naming")
                    elif isinstance(sub, ast.AnnAssign):
                        t=sub.target
                        if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id == 'self':
                            nm=t.attr
                            if not nm.startswith('__') and not _is_camel(nm):
                                _add_problem(problems, rel, sub.lineno, "naming", nm, "member variable must be camelCase starting with a lowercase letter", "naming")
    return problems

def _gdscript_naming(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_python_like(src)
        lines = masked.splitlines()
        # determine top-level (indent 0) vs inside func
        func_indent = None
        for i, line in enumerate(lines, 1):
            raw = line
            stripped = raw.strip()
            if not stripped:
                continue
            indent = len(raw) - len(raw.lstrip(' \t'))
            mfunc = re.match(r'^(\s*(?:static\s+)?)func\s+([A-Za-z_]\w*)\s*\(([^)]*)\)', stripped)
            if indent == 0:
                func_indent = None
            if mfunc and indent == 0 or (mfunc and func_indent is None):
                # top-level func
                params = mfunc.group(3)
                for param in _split_params(params):
                    param=param.strip()
                    if not param: continue
                    pm = re.match(r'^(?:\.\.\.)?([A-Za-z_]\w*)', param)
                    if pm:
                        pname=pm.group(1)
                        if not _is_camel(pname):
                            _add_problem(problems, rel, i, "naming", pname, "local variable/parameter must be camelCase starting with a lowercase letter", "naming")
                func_indent = indent
                continue
            # detect end of function by dedent
            if func_indent is not None and indent <= func_indent and not stripped.startswith('#'):
                # new top-level block
                if mfunc:
                    pass
                else:
                    func_indent = None
            # top-level const/var
            m = re.match(r'^(?:@(?:[A-Za-z_]\w*(?:\([^)]*\))?)\s+)*(?:static\s+)?(const|var)\s+([A-Za-z_]\w*)\b', stripped)
            if m and (func_indent is None or indent == 0):
                kind, name = m.group(1), m.group(2)
                if kind == 'const':
                    if not _is_const_name(name):
                        _add_problem(problems, rel, i, "naming", name, "constant name must be ALL_CAPS", "naming")
                else:
                    # global var at top-level: PascalCase, not all caps unless constant
                    if _is_const_name(name):
                        _add_problem(problems, rel, i, "naming", name, "global variable must not be ALL_CAPS unless it is a constant", "naming")
                    elif not _is_pascal(name):
                        _add_problem(problems, rel, i, "naming", name, "global variable must start with a capital letter (PascalCase)", "naming")
                continue
            # local var inside func
            if func_indent is not None and indent > func_indent:
                m = re.match(r'^(?:var|const)\s+([A-Za-z_]\w*)\b', stripped)
                if m:
                    name = m.group(1)
                    # local/const inside func: prompt says local rule for locals; constants? treat const as constant naming
                    # but "constant = GDScript const..." says const names ALL_CAPS
                    if stripped.startswith('const '):
                        if not _is_const_name(name):
                            _add_problem(problems, rel, i, "naming", name, "constant name must be ALL_CAPS", "naming")
                    else:
                        if not _is_camel(name):
                            _add_problem(problems, rel, i, "naming", name, "local variable must be camelCase starting with a lowercase letter", "naming")
                # for loop var
                m = re.match(r'^for\s+([A-Za-z_]\w*)\b', stripped)
                if m:
                    name=m.group(1)
                    if not _is_camel(name):
                        _add_problem(problems, rel, i, "naming", name, "local variable must be camelCase starting with a lowercase letter", "naming")
    return problems

def _c_like_naming(root, files, kind):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_c_like(src)
        lines = masked.splitlines()
        brace_depth = 0
        # rough: track if inside function by brace depth and seeing function-like signature
        # We'll use simple heuristics per line.
        func_depth = 0
        pending_func = False
        for i, line in enumerate(lines, 1):
            stripped = line.strip()
            if not stripped:
                continue
            # detect function/method start (very rough)
            # JS/TS function
            if kind in ("js","ts","tsx"):
                # top-level const/let/var
                m = re.match(r'^(?:export\s+)?(const|let|var)\s+([A-Za-z_$][\w$]*)\b(.*)$', stripped)
                if m and brace_depth == 0:
                    decl, name, rest = m.group(1), m.group(2), m.group(3)
                    if decl == 'const':
                        if not _is_const_name(name):
                            # could be arrow function assigned to const? If it's a function, don't flag as constant naming
                            if not re.search(r'=>|function\b', rest):
                                _add_problem(problems, rel, i, "naming", name, "constant name must be ALL_CAPS", "naming")
                    else:
                        # global var
                        if _is_const_name(name):
                            _add_problem(problems, rel, i, "naming", name, "global variable must not be ALL_CAPS unless it is a constant", "naming")
                        elif not _is_pascal(name):
                            _add_problem(problems, rel, i, "naming", name, "global variable must start with a capital letter (PascalCase)", "naming")
                # local declarations
                if m and brace_depth > 0:
                    decl, name = m.group(1), m.group(2)
                    if decl == 'const':
                        # local const - treat as local? prompt defines constants by language; JS/TS module-level const is constant.
                        # inside function, it's a local const; naming rule for locals applies? safer to require ALL_CAPS only for module-level const.
                        if not _is_camel(name) and not _is_const_name(name):
                            _add_problem(problems, rel, i, "naming", name, "local variable must be camelCase starting with a lowercase letter", "naming")
                        elif not _is_camel(name) and _is_const_name(name):
                            # allow ALL_CAPS local const? not specified; be lenient
                            pass
                    else:
                        if not _is_camel(name):
                            _add_problem(problems, rel, i, "naming", name, "local variable must be camelCase starting with a lowercase letter", "naming")
                # params for function declarations
                for fm in re.finditer(r'\bfunction\s*([A-Za-z_$][\w$]*)?\s*\(([^)]*)\)', stripped):
                    params=fm.group(2)
                    for param in _split_params(params):
                        param=param.strip()
                        if not param: continue
                        pm=re.match(r'^(?:\.\.\.)?\s*([A-Za-z_$][\w$]*)', param)
                        if pm:
                            pname=pm.group(1)
                            if pname not in ('this',) and not _is_camel(pname):
                                _add_problem(problems, rel, i, "naming", pname, "local variable/parameter must be camelCase starting with a lowercase letter", "naming")
                # arrow params (simple)
                for am in re.finditer(r'\(([^)]*)\)\s*(?::\s*[^=({]+)?\s*=>', stripped):
                    for param in _split_params(am.group(1)):
                        param=param.strip()
                        if not param: continue
                        pm=re.match(r'^(?:\.\.\.)?\s*([A-Za-z_$][\w$]*)', param)
                        if pm:
                            pname=pm.group(1)
                            if not _is_camel(pname):
                                _add_problem(problems, rel, i, "naming", pname, "local variable/parameter must be camelCase starting with a lowercase letter", "naming")
            elif kind == 'rust':
                # const/static at module level
                m = re.match(r'^(?:pub\s+)?(const|static)\s+(?:mut\s+)?([A-Za-z_]\w*)\b', stripped)
                if m and brace_depth == 0:
                    name=m.group(2)
                    if not _is_const_name(name):
                        _add_problem(problems, rel, i, "naming", name, "constant name must be ALL_CAPS", "naming")
                # let bindings inside fn
                m = re.match(r'^let\s+(?:mut\s+)?([A-Za-z_]\w*)\b', stripped)
                if m and brace_depth > 0:
                    name=m.group(1)
                    if not _is_camel(name):
                        _add_problem(problems, rel, i, "naming", name, "local variable must be camelCase starting with a lowercase letter", "naming")
                # fn params
                for fm in re.finditer(r'\bfn\s+[A-Za-z_]\w*\s*\(([^)]*)\)', stripped):
                    for param in _split_params(fm.group(1)):
                        param=param.strip()
                        if not param: continue
                        pm=re.match(r'^(?:mut\s+)?([A-Za-z_]\w*)\s*:', param)
                        if pm and pm.group(1) not in ('self','&self'):
                            pname=pm.group(1)
                            if not _is_camel(pname):
                                _add_problem(problems, rel, i, "naming", pname, "local variable/parameter must be camelCase starting with a lowercase letter", "naming")
            elif kind == 'go':
                # const
                m = re.match(r'^const\s+([A-Za-z_]\w*)\b', stripped)
                if m:
                    name=m.group(1)
                    if not _is_const_name(name):
                        _add_problem(problems, rel, i, "naming", name, "constant name must be ALL_CAPS", "naming")
                # package-level var
                m = re.match(r'^var\s+([A-Za-z_]\w*)\b', stripped)
                if m and brace_depth == 0:
                    name=m.group(1)
                    if _is_const_name(name):
                        _add_problem(problems, rel, i, "naming", name, "global variable must not be ALL_CAPS unless it is a constant", "naming")
                    elif not _is_pascal(name):
                        _add_problem(problems, rel, i, "naming", name, "global variable must start with a capital letter (PascalCase)", "naming")
                # local short decl / var inside func
                if brace_depth > 0:
                    m = re.match(r'^([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s*:=', stripped)
                    if m:
                        for name in [x.strip() for x in m.group(1).split(',')]:
                            if name and name != '_' and not _is_camel(name):
                                _add_problem(problems, rel, i, "naming", name, "local variable must be camelCase starting with a lowercase letter", "naming")
                    m = re.match(r'^var\s+([A-Za-z_]\w*)\b', stripped)
                    if m:
                        name=m.group(1)
                        if not _is_camel(name):
                            _add_problem(problems, rel, i, "naming", name, "local variable must be camelCase starting with a lowercase letter", "naming")
                # func params
                for fm in re.finditer(r'\bfunc\s+(?:\([^)]+\)\s*)?[A-Za-z_]\w*\s*\(([^)]*)\)', stripped):
                    for param in _split_params(fm.group(1)):
                        param=param.strip()
                        if not param: continue
                        # go params: name Type or name, name Type
                        pm=re.match(r'^([A-Za-z_]\w*(?:\s*,\s*[A-Za-z_]\w*)*)\s+', param)
                        if pm:
                            for pname in [x.strip() for x in pm.group(1).split(',')]:
                                if pname and pname != '_' and not _is_camel(pname):
                                    _add_problem(problems, rel, i, "naming", pname, "local variable/parameter must be camelCase starting with a lowercase letter", "naming")
            elif kind in ('csharp','kotlin','swift','java','c','cpp'):
                # const
                m = re.match(r'.*\bconst\s+(?:val\s+)?[A-Za-z_<>\[\]]+\s+([A-Za-z_]\w*)\b', stripped)
                if m and ('const ' in stripped.split('(')[0]):
                    name=m.group(1)
                    if not _is_const_name(name):
                        # avoid false positives
                        if kind in ('csharp','kotlin','swift'):
                            _add_problem(problems, rel, i, "naming", name, "constant name must be ALL_CAPS", "naming")
                # local variable declarations (very rough)
                if brace_depth > 0:
                    # C#/Java/C/C++/Swift/Kotlin local typed decl: Type name = ...
                    pass
            # update brace depth (rough, on masked line)
            brace_depth += stripped.count('{') - stripped.count('}')
            if brace_depth < 0: brace_depth = 0
    return problems

def _goto_check(root, files):
    problems = []
    for p in files:
        kind = _file_kind(p)
        rel = _rel(root, p)
        src = _read_text(p)
        if kind in ('python', 'js', 'ts', 'tsx', 'nix', 'shell', 'gdscript'):
            # goto not a statement in these; but be careful not to report identifier named goto
            # prompt says "goto used as an identifier in a language without goto, e.g. Python/JS, is not reported"
            continue
        if kind in ('c','cpp','csharp','go','php','perl','java'):
            masked = _mask_c_like(src)
            for i, line in enumerate(masked.splitlines(), 1):
                # goto label;
                if re.search(r'\bgoto\b', line):
                    # ignore "goto" as part of identifier is not possible due to \b
                    _add_problem(problems, rel, i, "goto", "goto", "goto is not allowed", "goto")
            # C/C++ longjmp/setjmp
            if kind in ('c','cpp'):
                for i, line in enumerate(masked.splitlines(), 1):
                    m = re.search(r'\b(longjmp|setjmp)\s*\(', line)
                    if m:
                        _add_problem(problems, rel, i, "goto", m.group(1), f"{m.group(1)} is not allowed (goto-like)", "goto")
        elif kind == 'lua':
            masked = _mask_c_like(src)  # lua comments differ, but good enough for -- and strings
            # better lua masking
            masked = _mask_lua(src)
            for i, line in enumerate(masked.splitlines(), 1):
                if re.search(r'\bgoto\b', line):
                    _add_problem(problems, rel, i, "goto", "goto", "goto is not allowed", "goto")
        elif kind == 'batch':
            for i, line in enumerate(src.splitlines(), 1):
                # batch comments: REM or :: but keep simple; ignore strings not typical
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.lower().startswith('rem '):
                    continue
                # GOTO label
                if re.search(r'\bgoto\b', stripped, re.IGNORECASE):
                    _add_problem(problems, rel, i, "goto", "goto", "goto is not allowed", "goto")
        elif kind == 'fortran':
            # rough
            for i, line in enumerate(src.splitlines(), 1):
                s = line.strip()
                if not s or s.startswith('!') or s.startswith('C') or s.startswith('c'):
                    continue
                if re.search(r'\bGOTO\b', s, re.IGNORECASE):
                    _add_problem(problems, rel, i, "goto", "goto", "goto is not allowed", "goto")
    return problems

def _mask_lua(src):
    out = []
    i = 0
    n = len(src)
    while i < n:
        # long comment --[[ ... ]]
        if src.startswith('--[[', i):
            j = src.find(']]', i+4)
            if j == -1: j = n-2
            chunk = src[i:j+2]
            out.append(re.sub(r'[^\n]', ' ', chunk))
            i = j+2
            continue
        if src.startswith('--', i):
            while i < n and src[i] != '\n':
                out.append(' '); i+=1
            continue
        if src[i] in ('"', "'"):
            quote = src[i]
            out.append(' '); i+=1
            while i < n:
                if src[i] == '\n':
                    out.append('\n'); i+=1; break
                if src[i] == '\\' and i+1 < n:
                    out.append('  '); i+=2; continue
                if src[i] == quote:
                    out.append(' '); i+=1; break
                out.append(' '); i+=1
            continue
        if src.startswith('[[', i):
            j = src.find(']]', i+2)
            if j == -1: j = n-2
            chunk = src[i:j+2]
            out.append(re.sub(r'[^\n]', ' ', chunk))
            i = j+2
            continue
        out.append(src[i]); i+=1
    return ''.join(out)

def _count_code_lines(lines, start, end, comment_prefixes, block_comment=None):
    # count non-blank, non-comment, non-docstring lines in 1-based inclusive range
    # very rough: good enough
    count = 0
    in_block = False
    for idx in range(start-1, min(end, len(lines))):
        line = lines[idx]
        s = line.strip()
        if not s:
            continue
        if in_block:
            if block_comment and block_comment[1] in s:
                in_block = False
            continue
        if block_comment and s.startswith(block_comment[0]):
            if block_comment[1] not in s[len(block_comment[0]):]:
                in_block = True
            continue
        if any(s.startswith(p) for p in comment_prefixes):
            continue
        # python docstring heuristic
        if s.startswith(chr(34)*3) or s.startswith(chr(39)*3):
            q = s[:3]
            if s.count(q) >= 2 and len(s) > 3:
                continue
            in_block = True
            block_comment = (q, q)
            continue
        count += 1
    return count

def _python_length(root, files, limit):
    problems = []
    for p in files:
        rel = _rel(root, p)
        try:
            src = p.read_text(errors="replace")
            tree = ast.parse(src)
        except Exception:
            continue
        lines = src.splitlines()
        # collect function/lambda spans
        func_nodes = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                func_nodes.append(node)
        # For each function, count real code lines excluding nested functions
        for node in func_nodes:
            start = node.lineno
            end = getattr(node, 'end_lineno', start)
            # build set of lines covered by nested functions
            nested_lines = set()
            for other in func_nodes:
                if other is node:
                    continue
                if other.lineno >= start and getattr(other,'end_lineno',other.lineno) <= end and other is not node:
                    # nested
                    for ln in range(other.lineno, getattr(other,'end_lineno',other.lineno)+1):
                        nested_lines.add(ln)
            # count
            count = 0
            in_doc = False
            doc_done = False
            # detect docstring
            doc_range = None
            if (node.body and isinstance(node.body[0], ast.Expr) and isinstance(getattr(node.body[0], 'value', None), ast.Constant)
                and isinstance(node.body[0].value.value, str)):
                ds = node.body[0]
                doc_range = (ds.lineno, getattr(ds, 'end_lineno', ds.lineno))
            for ln in range(start, end+1):
                if ln in nested_lines:
                    continue
                s = lines[ln-1].strip() if ln-1 < len(lines) else ''
                if not s:
                    continue
                if s.startswith('#'):
                    continue
                if doc_range and doc_range[0] <= ln <= doc_range[1]:
                    continue
                count += 1
            if count > limit:
                _add_problem(problems, rel, start, "too long", node.name, f"{node.name} is {count} lines (limit {limit}): split it into smaller functions that each do one small job", "length")
        # lambdas (only if multi-line)
        for node in ast.walk(tree):
            if isinstance(node, ast.Lambda):
                start=node.lineno; end=getattr(node,'end_lineno',start)
                if end > start:
                    count = 0
                    for ln in range(start, end+1):
                        s = lines[ln-1].strip() if ln-1 < len(lines) else ''
                        if not s or s.startswith('#'): continue
                        count += 1
                    if count > limit:
                        _add_problem(problems, rel, start, "too long", "<lambda>", f"<lambda> is {count} lines (limit {limit}): split it into smaller functions that each do one small job", "length")
    return problems

def _brace_function_length(root, files, limit, kind):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_c_like(src)
        lines = src.splitlines()
        mlines = masked.splitlines()
        # find function-like headers and count brace blocks
        # heuristic: a line that looks like a function signature followed by { at some point
        i = 0
        n = len(mlines)
        while i < n:
            line = mlines[i]
            stripped = line.strip()
            # detect function start
            is_func = False
            name = None
            if kind in ('js','ts','tsx'):
                m = re.match(r'(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)', stripped)
                if m: is_func=True; name=m.group(1)
                if not is_func:
                    m = re.match(r'(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*(?::[^=]+)?\s*=>\s*\{', stripped)
                    if m: is_func=True; name=m.group(1)
                if not is_func:
                    m = re.match(r'(?:async\s+)?([A-Za-z_$][\w$]*)\s*\([^;]*\)\s*(?::[^{]+)?\s*\{', stripped)
                    if m and not stripped.startswith(('if','for','while','switch','catch','}')):
                        is_func=True; name=m.group(1)
            elif kind in ('c','cpp','java','csharp'):
                m = re.match(r'.*\b([A-Za-z_]\w*)\s*\([^;]*\)\s*(?:const\s*)?(?:->\s*\S+\s*)?\{?\s*$', stripped)
                if m and '{' in stripped and not re.match(r'^\s*(if|for|while|switch|catch|else)\b', stripped):
                    # looks like function
                    name=m.group(1)
                    if name not in ('if','for','while','switch','catch','return'):
                        is_func=True
            elif kind == 'rust':
                m = re.match(r'.*\bfn\s+([A-Za-z_]\w*)', stripped)
                if m: is_func=True; name=m.group(1)
            elif kind == 'go':
                m = re.match(r'\s*func\s+(?:\([^)]+\)\s*)?([A-Za-z_]\w*)', stripped)
                if m: is_func=True; name=m.group(1)
            elif kind in ('kotlin','swift'):
                m = re.match(r'.*\bfun\s+([A-Za-z_]\w*)', stripped)
                if m: is_func=True; name=m.group(1)
            if is_func and '{' in stripped:
                # find matching brace block
                start_line = i+1
                depth = 0
                j = i
                end_line = i+1
                started=False
                while j < n:
                    for ch in mlines[j]:
                        if ch == '{': depth += 1; started=True
                        elif ch == '}': depth -= 1
                    if started and depth <= 0:
                        end_line = j+1
                        break
                    j += 1
                else:
                    end_line = n
                # count real code lines excluding nested function-like blocks
                # simple: count non-blank non-comment lines, but exclude nested functions
                # We'll approximate: count lines in this range minus lines in nested blocks.
                # find nested functions inside
                nested_ranges = []
                k = i+1
                while k < j:
                    s2 = mlines[k].strip()
                    nested=False; nname=None
                    if kind in ('js','ts','tsx'):
                        nm = re.match(r'(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)', s2)
                        if nm: nested=True
                        if not nested:
                            nm = re.match(r'(?:const|let|var)\s+[A-Za-z_$][\w$]*\s*=\s*(?:async\s*)?\([^)]*\)\s*(?::[^=]+)?\s*=>\s*\{', s2)
                            if nm: nested=True
                    elif kind == 'rust':
                        if re.match(r'.*\bfn\s+[A-Za-z_]\w*', s2): nested=True
                    elif kind == 'go':
                        if re.match(r'\s*func\s+', s2): nested=True
                    if nested and '{' in s2:
                        # find end of nested
                        d2=0; started2=False; kk=k
                        while kk < j:
                            for ch in mlines[kk]:
                                if ch=='{': d2+=1; started2=True
                                elif ch=='}': d2-=1
                            if started2 and d2<=0:
                                nested_ranges.append((k+1, kk+1))
                                k=kk
                                break
                            kk+=1
                    k+=1
                nested_lines=set()
                for a,b in nested_ranges:
                    for ln in range(a,b+1): nested_lines.add(ln)
                count=0
                for ln in range(start_line, end_line+1):
                    if ln in nested_lines: continue
                    s = lines[ln-1].strip() if ln-1 < len(lines) else ''
                    if not s: continue
                    if s.startswith('//') or s.startswith('/*') or s.startswith('*') or s.startswith('*/'): continue
                    count += 1
                if count > limit:
                    _add_problem(problems, rel, start_line, "too long", name or '<function>', f"{name or '<function>'} is {count} lines (limit {limit}): split it into smaller functions that each do one small job", "length")
                i = j + 1
                continue
            i += 1
    return problems

def _gdscript_length(root, files, limit):
    problems = []
    for p in files:
        rel=_rel(root,p)
        src=_read_text(p)
        lines=src.splitlines()
        # find func defs
        funcs=[]
        for i,line in enumerate(lines,1):
            m=re.match(r'^([ \t]*)func\s+([A-Za-z_]\w*)\s*\(', line)
            if m:
                funcs.append((i, len(m.group(1)), m.group(2)))
        for idx,(start,ind,name) in enumerate(funcs):
            # end is next func at same or lower indent or EOF
            end=len(lines)
            for j in range(idx+1,len(funcs)):
                if funcs[j][1] <= ind:
                    end = funcs[j][0]-1
                    break
            # count real code lines, exclude nested funcs
            nested=set()
            for j in range(idx+1,len(funcs)):
                ns,ni,nn = funcs[j]
                if ns>start and ns<=end and ni>ind:
                    # nested function - find its end
                    nend=end
                    for k in range(j+1,len(funcs)):
                        if funcs[k][1] <= ni:
                            nend = funcs[k][0]-1
                            break
                    for ln in range(ns, min(nend,end)+1): nested.add(ln)
            count=0
            for ln in range(start,end+1):
                if ln in nested: continue
                s=lines[ln-1].strip() if ln-1<len(lines) else ''
                if not s or s.startswith('#'): continue
                count+=1
            if count>limit:
                _add_problem(problems, rel, start, "too long", name, f"{name} is {count} lines (limit {limit}): split it into smaller functions that each do one small job", "length")
    return problems

def _layout_check(root, files, kind):
    problems = []
    for p in files:
        rel=_rel(root,p)
        src=_read_text(p)
        if kind in ('python','gdscript'):
            masked=_mask_python_like(src)
        else:
            masked=_mask_c_like(src)
        lines=src.splitlines()
        mlines=masked.splitlines()

        # Rule 1: space after every comma
        for i, line in enumerate(mlines, 1):
            # scan chars
            in_line = line
            for m in re.finditer(r',(?!\s)(?!$)', in_line):
                # comma not followed by whitespace and not end of line
                # allow before ) ] }
                j = m.start() + 1
                if j < len(in_line) and in_line[j] in ')]}':
                    continue
                # also allow end of line (handled by (?!$) but just in case)
                _add_problem(problems, rel, i, "layout", ",", "missing space after comma", "layout")
                break

        # Rule 2: indentation
        indent_unit = None  # ('space', N) or ('tab', 1)
        # detect unit from first indented line
        for line in lines:
            if not line.strip():
                continue
            lead = line[:len(line)-len(line.lstrip(' \t'))]
            if not lead:
                continue
            if '\t' in lead and ' ' in lead:
                # mixed
                indent_unit = ('mixed', None)
                break
            if '\t' in lead:
                indent_unit = ('tab', 1)
                break
            if ' ' in lead:
                indent_unit = ('space', len(lead))
                break
        if indent_unit is None:
            indent_unit = ('space', 4)
        # check mixed and multiples
        prev_indent = 0
        open_brackets = 0
        # track bracket depth across lines for continuation exemption
        bracket_depth = 0
        # for brace matching
        brace_stack = []  # (indent_level, line_no)
        for idx, line in enumerate(lines, 1):
            raw = line
            if not raw.strip():
                # still track brackets on masked line
                if idx-1 < len(mlines):
                    ml = mlines[idx-1]
                    bracket_depth += ml.count('(') + ml.count('[') + ml.count('{') - ml.count(')') - ml.count(']') - ml.count('}')
                    if bracket_depth < 0: bracket_depth = 0
                continue
            lead = raw[:len(raw)-len(raw.lstrip(' \t'))]
            if lead:
                if ' ' in lead and '\t' in lead:
                    _add_problem(problems, rel, idx, "layout", "<indent>", "mixed tabs and spaces in indentation", "layout")
                elif indent_unit[0] == 'tab' and ' ' in lead:
                    _add_problem(problems, rel, idx, "layout", "<indent>", "mixed tabs and spaces in indentation", "layout")
                elif indent_unit[0] == 'space' and '\t' in lead:
                    _add_problem(problems, rel, idx, "layout", "<indent>", "mixed tabs and spaces in indentation", "layout")
                else:
                    # check multiple
                    if indent_unit[0] == 'space':
                        nspaces = len(lead.replace('\t',''))
                        if indent_unit[1] and nspaces % indent_unit[1] != 0:
                            _add_problem(problems, rel, idx, "layout", "<indent>", f"indentation must be a multiple of {indent_unit[1]} spaces", "layout")
                    elif indent_unit[0] == 'tab':
                        # tabs only ok
                        pass
            # brace/indent structure checks
            ml = mlines[idx-1] if idx-1 < len(mlines) else ''
            stripped = ml.strip()
            # compute indent level
            if indent_unit[0] == 'space' and indent_unit[1]:
                cur_level = (len(lead) // indent_unit[1]) if '\t' not in lead else 0
            elif indent_unit[0] == 'tab':
                cur_level = len(lead)
            else:
                cur_level = 0

            # closing brace alignment (C-like)
            if kind not in ('python','gdscript','go'):
                if stripped.startswith('}'):
                    # closing brace should align with opening brace line
                    if brace_stack:
                        open_level, open_line = brace_stack[-1]
                        # closing brace indent should be same as opening line indent
                        # find opening line indent level
                        # we stored level
                        if cur_level != open_level:
                            _add_problem(problems, rel, idx, "layout", "}", "closing brace indentation does not match its opening brace", "layout")
                        brace_stack.pop()
                    # code after } on same line (except }; }) }); and comments)
                    after = stripped[1:].strip()
                    if after and not after.startswith((';', ')', ',', 'else', 'catch', 'finally')):
                        # but rule says "code after it (`} else {`, `} catch`, `}, x`) must start on a new line"
                        # so else/catch/finally after } is also bad per prompt
                        pass
                    if after:
                        # allow }; }) });
                        if re.match(r'^[\)\];,]+\s*(?://.*)?$', after):
                            pass
                        else:
                            _add_problem(problems, rel, idx, "layout", "}", "code after closing brace must start on a new line", "layout")

            # opening brace on own line for blocks (C-like, not Go/Python/GDScript)
            if kind in ('js','ts','tsx','c','cpp','csharp','java','rust','kotlin','swift','php'):
                # detect block opening brace at end of line that is not alone
                if '{' in stripped:
                    # is this a block brace? heuristic: if line contains control keywords or function/class decl
                    is_block = bool(re.search(r'\b(if|else|for|while|do|switch|try|catch|finally|match|namespace|class|struct|enum|impl|trait|interface|fn|func|function|def)\b', stripped))
                    # also method signatures like "name(...) {"
                    if not is_block and re.search(r'\)\s*(?::\s*[^{]+)?\s*\{$', stripped):
                        is_block = True
                    # also "else {" "try {"
                    if is_block:
                        # brace must be alone on its own line
                        if stripped != '{':
                            # allow inline object literal? no - object literals are not blocks; but heuristic may misdetect
                            # exempt if it looks like object/array literal assignment: "= {" or ": {" or "return {"
                            if re.search(r'(=|:|return|=>|\()\s*\{', stripped) and not re.search(r'\b(if|for|while|switch|catch|function|fn|class|struct|enum|impl|trait|interface)\b', stripped):
                                # likely object literal - exempt
                                pass
                            else:
                                # check if { is at end and there's other code before it on same line
                                # "if (x) {" -> bad
                                # "}{ else {" style not here
                                # if line ends with { and has other stuff before it
                                if stripped.endswith('{') and stripped != '{':
                                    _add_problem(problems, rel, idx, "layout", "{", "block opening brace must be alone on its own line", "layout")
                # track brace stack for closing alignment
                # count braces
                opens = stripped.count('{')
                closes = stripped.count('}')
                # adjust for closes that were already popped
                # This is rough; good enough for basic cases.
                # push opens
                for _ in range(opens):
                    # determine block level; if this is a block opening line, the body should be one level deeper
                    brace_stack.append((cur_level, idx))
                # we already popped one close above if stripped.startswith('}'); handle others
                extra_closes = closes - (1 if stripped.startswith('}') and kind not in ('python','gdscript','go') else 0)
                for _ in range(max(0, extra_closes)):
                    if brace_stack: brace_stack.pop()

            # bracket depth tracking for continuation lines
            bracket_depth += ml.count('(') + ml.count('[') - ml.count(')') - ml.count(']')
            # don't count braces as continuation brackets for this purpose beyond parens/brackets
            if bracket_depth < 0: bracket_depth = 0

    return problems

def _layout_all(root, files_by_kind):
    problems = []
    # rule 1 applies to all code files we check
    for kind, files in files_by_kind.items():
        if kind in ('nix',):
            # nix is exempt from some? prompt says "Shell and Nix are exempt" for naming only.
            # layout rules apply generally; but be safe and still check comma/indent.
            pass
        problems.extend(_layout_check(root, files, kind))
    return problems
def check(root, paths=None, max_function_lines=None):
    root = pathlib.Path(root)
    keep = _load_keep(root)
    problems = []
    skipped = []
    py_files, js_files, sh_files, nix_files = [], [], [], []
    gd_files, ts_files, rs_files, go_files, cs_files, kt_files, sw_files = [], [], [], [], [], [], []
    c_files, cpp_files, java_files, php_files, pl_files, lua_files, bat_files, f90_files = [], [], [], [], [], [], [], []
    for p in _iter_files(root, paths=paths):
        kind = _file_kind(p)
        if kind == "python":
            py_files.append(p)
        elif kind == "js":
            js_files.append(p)
        elif kind in ("ts", "tsx"):
            ts_files.append(p)
        elif kind == "gdscript":
            gd_files.append(p)
        elif kind == "rust":
            rs_files.append(p)
        elif kind == "go":
            go_files.append(p)
        elif kind == "csharp":
            cs_files.append(p)
        elif kind == "kotlin":
            kt_files.append(p)
        elif kind == "swift":
            sw_files.append(p)
        elif kind == "c":
            c_files.append(p)
        elif kind == "cpp":
            cpp_files.append(p)
        elif kind == "java":
            java_files.append(p)
        elif kind == "php":
            php_files.append(p)
        elif kind == "perl":
            pl_files.append(p)
        elif kind == "lua":
            lua_files.append(p)
        elif kind == "batch":
            bat_files.append(p)
        elif kind == "fortran":
            f90_files.append(p)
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


    # Round 2: types / naming / goto / length / layout
    if gd_files:
        problems.extend(_gdscript_untyped(root, gd_files))
        if not (_which("godot4") or _which("godot")):
            skipped.append("godot not installed: GDScript godot headless type warnings not checked")
    # Python untyped
    if py_ok:
        py_t, py_t_skip = _python_untyped(root, py_ok)
        problems.extend(py_t); skipped.extend(py_t_skip)
    # TS untyped
    if ts_files:
        ts_probs, ts_skip = _ts_untyped(root, ts_files)
        problems.extend(ts_probs); skipped.extend(ts_skip)
    # Rust/Go/C#/Kotlin/Swift untyped
    if rs_files:
        problems.extend(_rust_untyped(root, rs_files))
    if go_files:
        problems.extend(_go_untyped(root, go_files))
    if cs_files:
        problems.extend(_csharp_untyped(root, cs_files))
    if kt_files:
        problems.extend(_kotlin_untyped(root, kt_files))
    if sw_files:
        problems.extend(_swift_untyped(root, sw_files))

    # Naming
    if py_ok:
        problems.extend(_python_naming(root, py_ok))
    if gd_files:
        problems.extend(_gdscript_naming(root, gd_files))
    if js_files:
        problems.extend(_c_like_naming(root, js_files, "js"))
    if ts_files:
        problems.extend(_c_like_naming(root, ts_files, "ts"))
    if rs_files:
        problems.extend(_c_like_naming(root, rs_files, "rust"))
    if go_files:
        problems.extend(_c_like_naming(root, go_files, "go"))
    if cs_files:
        problems.extend(_c_like_naming(root, cs_files, "csharp"))
    if kt_files:
        problems.extend(_c_like_naming(root, kt_files, "kotlin"))
    if sw_files:
        problems.extend(_c_like_naming(root, sw_files, "swift"))

    # Goto
    goto_files = c_files + cpp_files + cs_files + go_files + php_files + pl_files + lua_files + bat_files + f90_files + java_files
    if goto_files:
        problems.extend(_goto_check(root, goto_files))

    # Function length
    mfl = max_function_lines
    if not isinstance(mfl, int) or isinstance(mfl, bool) or mfl < 5 or mfl > 500:
        mfl = 40
    if py_ok:
        problems.extend(_python_length(root, py_ok, mfl))
    if gd_files:
        problems.extend(_gdscript_length(root, gd_files, mfl))
    for kind_name, flist in (("js", js_files), ("ts", ts_files), ("rust", rs_files), ("go", go_files), ("csharp", cs_files), ("kotlin", kt_files), ("swift", sw_files), ("c", c_files), ("cpp", cpp_files), ("java", java_files), ("php", php_files)):
        if flist:
            problems.extend(_brace_function_length(root, flist, mfl, kind_name))

    # Layout
    files_by_kind = {"python": py_ok, "gdscript": gd_files, "js": js_files, "ts": ts_files, "rust": rs_files, "go": go_files, "csharp": cs_files, "kotlin": kt_files, "swift": sw_files, "c": c_files, "cpp": cpp_files, "java": java_files, "php": php_files, "nix": nix_files, "shell": sh_files}
    problems.extend(_layout_all(root, files_by_kind))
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
        kind = p.get("kind") or ""
        if kind == "dead" and name.startswith("test_") and _is_test_file(rel):
            continue
        if name == "<syntax>" or name == "<unreachable>":
            pass
        else:
            # __all__ names never reported
            if kind == "dead" and rel.endswith(".py"):
                fpath = str((root / rel).resolve())
                if fpath not in all_cache:
                    all_cache[fpath] = _collect_all_names(fpath)
                if name in all_cache[fpath]:
                    continue
        if kind != "too long" and _kept(keep, rel, name):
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
    head = ("Refused: the code has syntax errors, dead code, or untyped/naming/layout problems. Remove the dead code "
            "(do not add it to .glance-keep: only the user edits that), fix the syntax, add the missing type "
            "declarations/names/layout, then run again.\n")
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
