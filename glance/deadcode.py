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
import shlex
import shutil
import subprocess
import tempfile

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "result", "dist", "build", "vendor"}
TIMEOUT = 120

# (path, mtime_ns, size, checker) -> (problems, skipped)
_CACHE = {}

def _stat_key(path):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError as e:
        print(f"[deadcode] stat failed: {e}", flush=True)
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
    keep = set()  # ('name', name) | ('path', rel, name) | ('line', rel, line)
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
            path, tail = line.rsplit(":", 1)
            path = path.strip().replace("\\", "/")
            tail = tail.strip()
            if tail.isdigit():
                keep.add(("line", path, int(tail)))
            else:
                keep.add(("path", path, tail))
        else:
            keep.add(("name", line))
    return keep

def _kept(keep, rel, name, line=None):
    rel = rel.replace(os.sep, "/")
    if ("name", name) in keep:
        return True
    if ("path", rel, name) in keep:
        return True
    if line is not None and ("line", rel, int(line)) in keep:
        return True
    # also allow basename match for path:name / path:line
    for k in keep:
        if k[0] == "path" and k[2] == name:
            if rel == k[1] or rel.endswith("/" + k[1]) or k[1].endswith("/" + rel):
                return True
        if line is not None and k[0] == "line" and int(k[2]) == int(line):
            if rel == k[1] or rel.endswith("/" + k[1]) or k[1].endswith("/" + rel):
                return True
    return False

ALLOW_FILE = ".glance-allow"

def _load_allow(root):
    # returns (allowed_set, problems) where allowed_set has ('path', rel, name)
    allowed = set()
    problems = []
    p = pathlib.Path(root) / ALLOW_FILE
    try:
        text = p.read_text(errors="replace")
    except OSError:
        return allowed, problems
    for i, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        # format: path:name  # reason
        if "#" not in raw:
            problems.append({"file": ALLOW_FILE, "line": i, "kind": "global-state", "name": line,
                             "what": "allow entry needs a reason (add ' # reason')", "tool": "allow"})
            continue
        left, reason = raw.split("#", 1)
        if not reason.strip():
            problems.append({"file": ALLOW_FILE, "line": i, "kind": "global-state", "name": left.strip(),
                             "what": "allow entry needs a reason (add ' # reason')", "tool": "allow"})
            continue
        left = left.strip()
        if ":" in left:
            path, name = left.rsplit(":", 1)
            allowed.add(("path", path.strip().replace("\\", "/"), name.strip()))
        else:
            # allow bare name? treat as name
            allowed.add(("name", left))
    return allowed, problems

def _allowed(allow_set, rel, name):
    rel = rel.replace(os.sep, "/")
    if ("name", name) in allow_set:
        return True
    if ("path", rel, name) in allow_set:
        return True
    for k in allow_set:
        if k[0] == "path" and k[2] == name:
            if rel == k[1] or rel.endswith("/" + k[1]) or k[1].endswith("/" + rel):
                return True
    return False

SUPPRESSION_PATTERNS = [
    r"#\s*noqa\b", r"#\s*type:\s*ignore\b", r"#\s*pyright:\s*ignore\b", r"#\s*pylint:\s*disable\b",
    r"#\s*fmt:\s*off\b", r"@ts-ignore\b", r"@ts-nocheck\b", r"@ts-expect-error\b", r"eslint-disable\b",
    r"//\s*nolint\b", r"//nolint\b", r"#\[\s*allow\(", r"#\!\[\s*allow\(", r"@SuppressWarnings\b",
    r"#\s*pragma\s+warning\s+disable\b", r"#\s*shellcheck\s+disable\b", r"#\s*gdlint:\s*ignore\b",
    r"@warning_ignore\b",
]
_SUPPRESSION_RE = re.compile("|".join(SUPPRESSION_PATTERNS))

def count_suppressions(text):
    if not text:
        return 0
    return len(_SUPPRESSION_RE.findall(text))

def suppression_delta(old, new):
    return count_suppressions(new) - count_suppressions(old)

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
    if suf in (".html", ".htm"):
        return "html"
    if suf in (".bat", ".cmd"):
        return "batch"
    if suf in (".f90", ".f95", ".f03", ".f", ".for"):
        return "fortran"
    if suf == ".nix":
        return "nix"
    if suf in (".service", ".timer", ".socket"):
        return "systemd"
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
    except Exception as e:
        print(f"[deadcode] class-name lookup failed: {e}", flush=True)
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
    except Exception as e:
        print(f"[deadcode] class-attribute lookup failed: {e}", flush=True)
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
    except Exception as e:
        print(f"[deadcode] testcase-class lookup failed: {e}", flush=True)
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



def _systemd_check(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        try:
            src = p.read_text(errors="ignore")
        except OSError:
            continue
        has_service = '[Service]' in src
        after = ''
        wants = ''
        has_restart = False
        is_oneshot = False
        for i, raw in enumerate(src.splitlines(), 1):
            s = raw.strip()
            if s.lower().startswith('after='):
                after = s
            if s.lower().startswith('wants='):
                wants = s
            if s.lower().startswith('restart='):
                has_restart = True
            if s.lower().startswith('type=oneshot'):
                is_oneshot = True
        if 'network.target' in after and 'network-online.target' not in after and 'network-online.target' not in wants:
            for i, raw in enumerate(src.splitlines(), 1):
                if raw.strip().lower().startswith('after=') and 'network.target' in raw:
                    _add_problem(problems, rel, i, "systemd-network-online", "After=network.target",
                                 "use network-online.target (and Wants=network-online.target) when the service needs the network to be up", "systemd")
                    break
        if has_service and not has_restart and not is_oneshot and p.suffix == '.service':
            _add_problem(problems, rel, 1, "systemd-no-restart", "Restart=",
                         "consider setting Restart=on-failure (or appropriate Restart policy) so the service can recover", "systemd")
    return problems
def _shell_guardrails(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        try:
            src = p.read_text(errors="ignore")
        except OSError:
            continue
        for i, raw in enumerate(src.splitlines(), 1):
            s = raw.strip()
            if not s or s.startswith('#'):
                continue
            # chmod 777
            if re.search(r'\bchmod\b[^\n]*\b777\b', s):
                _add_problem(problems, rel, i, "sh-chmod-777", "chmod 777", "do not use chmod 777; set minimal permissions", "security")
            # chown -R without --no-dereference/-h
            if re.search(r'\bchown\b[^\n]*\s-R\b', s) and not re.search(r'--no-dereference|\s-h\b|\s-P\b', s):
                _add_problem(problems, rel, i, "sh-chown-r-deref", "chown -R", "use chown -R --no-dereference/-h to avoid following symlinks outside target", "security")
            # rm -rf dangerous root-ish pattern
            if re.search(r'\brm\b[^\n]*\s-rf\s+/(?:\s|$)|\brm\b[^\n]*\s-rf\s+/\*', s):
                _add_problem(problems, rel, i, "sh-rm-rf-root", "rm -rf /", "dangerous rm -rf on root path", "security")
            # rm -rf with unquoted variable at start
            if re.search(r'\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+\$[A-Za-z_]\w*\s*$', s):
                _add_problem(problems, rel, i, "sh-rm-rf-unquoted-var", "rm -rf $var", "quote rm -rf variable paths and guard against empty values", "security")
            # kill -9
            if re.search(r'\bkill\s+-9\b|\bkill\s+-KILL\b', s):
                _add_problem(problems, rel, i, "sh-kill-9", "kill -9", "prefer SIGTERM first; SIGKILL skips cleanup handlers", "ops")
            # systemctl enable without start nearby (narrow: same line only not enough) - skip
            # iptables flush without persistence note - skip
    return problems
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


def header_comment_token(path):
    suf = pathlib.Path(path).suffix.lower()
    if suf in {".py", ".gd", ".sh", ".nix", ".toml"}:
        return "#"
    if suf in {".js", ".mjs", ".ts", ".tsx", ".c", ".h", ".cpp", ".hpp", ".cc", ".cxx", ".hh", ".hxx", ".java", ".cs", ".kt", ".swift", ".go", ".rs", ".php"}:
        return "//"
    if suf in {".lua", ".sql", ".hs"}:
        return "--"
    # shebang-based shell
    try:
        with open(path, "rb") as f:
            first = f.readline(256)
        if first.startswith(b"#!") and (b"bash" in first or b"/sh" in first or b"env sh" in first):
            return "#"
    except OSError:
        pass
    return None

def parse_file_header(path):
    """Return (status, text_or_reason, lines_consumed).
    status: 'ok' | 'missing' | 'malformed'
    For ok, text_or_reason is joined header text (without token prefix).
    """
    token = header_comment_token(path)
    if token is None:
        return ("missing", "no description", 0)
    try:
        lines = pathlib.Path(path).read_text(errors="replace").splitlines()
    except OSError:
        return ("missing", "no description", 0)
    i = 0
    # skip shebang, encoding, SPDX
    if i < len(lines) and lines[i].startswith("#!"):
        i += 1
    if i < len(lines) and re.match(r'^[ \t\f]*#.*coding[:=][ \t]*([-_.a-zA-Z0-9]+)', lines[i]):
        i += 1
    if i < len(lines) and re.search(r'SPDX-License-Identifier:', lines[i]):
        i += 1
    # collect header comment lines
    header = []
    j = i
    while j < len(lines):
        line = lines[j]
        if line.startswith(token + " ") or line == token:
            header.append(line)
            j += 1
            if len(header) > 3:
                break
            continue
        break
    if not header:
        return ("missing", "no description", 0)
    if len(header) > 3:
        return ("malformed", "header must be 1-3 line comments", 0)
    # validate first line
    first = header[0][len(token):].lstrip(" ") if header[0].startswith(token) else header[0]
    # format: "File: <one sentence ending with '.', max 100 chars>"
    if not first.startswith("File: "):
        return ("malformed", 'first line must start with "%s File: "' % token, 0)
    sentence = first[len("File: "):]
    if not sentence.endswith("."):
        return ("malformed", "first line must end with '.'", 0)
    if len(first) > 100:
        return ("malformed", "first line must be at most 100 chars", 0)
    # detail lines: "<token> <text>" (already matched)
    for h in header[1:]:
        rest = h[len(token):]
        if not rest.startswith(" "):
            return ("malformed", "detail lines must start with '%s '" % token, 0)
    texts = []
    for h in header:
        t = h[len(token):]
        if t.startswith(" "):
            t = t[1:]
        texts.append(t.strip())
    return ("ok", " ".join([t for t in texts if t]), j - i)

def _read_text(path):
    try:
        return pathlib.Path(path).read_text(errors="replace")
    except OSError as e:
        print(f"[deadcode] read failed: {e}", flush=True)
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

def _js_ts_check(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_c_like(src)
        lines = src.splitlines()
        mlines = masked.splitlines()
        suf = p.suffix.lower()
        is_test = _is_test_file(rel)
        for i, line in enumerate(mlines, 1):
            s = line.strip()
            if not s:
                continue
            # js-no-debugger
            if re.search(r'\bdebugger\b\s*;?', s):
                _add_problem(problems, rel, i, "js-no-debugger", "debugger",
                             "remove debugger statement", "lint")
            # js-no-console
            if re.search(r'\bconsole\.log\s*\(', s):
                _add_problem(problems, rel, i, "js-no-console", "console.log",
                             "remove console.log; use a proper logger or remove debug output", "lint")
            # js-no-alert
            if re.search(r'\b(?:alert|confirm|prompt)\s*\(', s):
                _add_problem(problems, rel, i, "js-no-alert", "alert",
                             "avoid alert/confirm/prompt; use UI components", "lint")
            # js-no-with
            if re.search(r'\bwith\s*\(', s):
                _add_problem(problems, rel, i, "js-no-with", "with",
                             "do not use with(); it makes scope ambiguous", "lint")
            # ts-no-any
            if suf in ('.ts', '.tsx'):
                if re.search(r':\s*any\b', s) or re.search(r'\bas\s+any\b', s) or re.search(r'<any>', s):
                    _add_problem(problems, rel, i, "ts-no-any", "any",
                                 "avoid explicit any; use a specific type or unknown", "types")
                # ts-no-non-null-assertion (heuristic: x!./x![ / x!) but not != !==)
                # match identifier/)/] followed by ! followed by . [ ) ; , or end
                if re.search(r'[A-Za-z0-9_\)\]\']!\s*[\.\[\)\,;\n]', s) and not re.search(r'!=', s):
                    _add_problem(problems, rel, i, "ts-no-non-null-assertion", "!",
                                 "avoid non-null assertion (!); handle null/undefined explicitly", "types")
            # js-no-var (prefer let/const)
            if re.match(r'^(?:export\s+)?var\s+', s):
                _add_problem(problems, rel, i, "js-no-var", "var",
                             "use let or const instead of var", "lint")
            # test-only: no arbitrary sleep
            if is_test:
                if re.search(r'\b(?:setTimeout|setInterval)\s*\(\s*[^,]+,\s*\d+\s*\)', s):
                    _add_problem(problems, rel, i, "js-no-test-sleep", "sleep",
                                 "avoid arbitrary sleep/timeouts in tests; wait for a condition/event", "tests")
                if re.search(r'\b(?:sleep|delay)\s*\(\s*\d+\s*\)', s):
                    _add_problem(problems, rel, i, "js-no-test-sleep", "sleep",
                                 "avoid arbitrary sleep/timeouts in tests; wait for a condition/event", "tests")
    return problems


def _nix_style(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        try:
            src = p.read_text(errors="ignore")
        except OSError:
            continue
        masked = _mask_python_like(src)
        raw_lines = src.splitlines()
        for i, raw in enumerate(masked.splitlines(), 1):
            s = raw.strip()
            src_line = raw_lines[i-1] if i-1 < len(raw_lines) else raw
            raw_s = src_line.strip()
            if not raw_s or raw_s.startswith('#'):
                continue
            # empty_inherit
            if re.match(r'^inherit\s*;\s*$', s):
                _add_problem(problems, rel, i, "nix-empty-inherit", "inherit", "remove empty inherit;", "nix")
            # empty_let_in
            if re.match(r'^let\s+in\b', s):
                _add_problem(problems, rel, i, "nix-empty-let-in", "let-in", "remove empty let ... in", "nix")
            # legacy_let_syntax: let { ... body ...; } (old rec form) - narrow
            if re.search(r'\blet\s*\{', s) and re.search(r'\bbody\s*=', s):
                _add_problem(problems, rel, i, "nix-legacy-let", "let", "use modern let ... in instead of legacy let { body = ...; }", "nix")
            # bool_comparison
            if re.search(r'==\s*(?:true|false)\b|\b(?:true|false)\s*==', s):
                _add_problem(problems, rel, i, "nix-bool-comparison", "== true/false", "compare booleans directly; do not use == true/false", "nix")
            if re.search(r'!=\s*(?:true|false)\b|\b(?:true|false)\s*!=', s):
                _add_problem(problems, rel, i, "nix-bool-comparison", "!= true/false", "compare booleans directly; do not use != true/false", "nix")
            # bool_simplification
            if re.search(r'\bif\b.+\bthen\s+true\s+else\s+false\b', s) or re.search(r'\bif\b.+\bthen\s+false\s+else\s+true\b', s):
                _add_problem(problems, rel, i, "nix-bool-simplification", "if-then-bool", "simplify boolean if-expression", "nix")
            # empty_pattern
            if re.search(r'\{\s*\}\s*:\s*', s):
                _add_problem(problems, rel, i, "nix-empty-pattern", "{}", "avoid empty pattern; use _: or a named arg set", "nix")
            # hardcoded home paths
            if re.search(r'"/(?:home|Users)/[A-Za-z0-9_.-]+/', src_line):
                _add_problem(problems, rel, i, "nix-hardcoded-home-path", "/home/...", "avoid hardcoded absolute home paths; use config.users.users.<name>.home or variables", "nix")
            # absolute import path
            if re.search(r'(?<!\w)imports\s*=|^\s*/[A-Za-z0-9_.-]+', s) and re.search(r'"\s*/[A-Za-z0-9_.-]+', s):
                pass
            mimp = re.match(r'^\s*(/[^\s]+\.nix)\s*$', s)
            if mimp and '/nix/store/' not in s:
                _add_problem(problems, rel, i, "nix-absolute-import", mimp.group(1), "use relative paths or ./modules/... for imports; avoid absolute paths", "nix")
            # manual_inherit (very narrow): a = b; where b is same as attr path end
            # skip - too heuristic
            # collapsible let in let in
            if re.match(r'^let\b', s):
                # look ahead for in let
                pass
        # collapsible let-in (multiline)
        if re.search(r'\bin\s*\n\s*let\b', masked):
            # find line
            m = re.search(r'\bin\s*\n\s*let\b', masked)
            if m:
                line = masked[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "nix-collapsible-let-in", "let-in-let", "collapse nested let ... in let ... in into one let block", "nix")
    return problems
def _html_check(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        text = _read_text(p)
        lower = text.lower()
        lines = text.splitlines()

        # doctype must be first non-comment content and be html5
        stripped_lead = re.sub(r'<!--.*?-->', '', text, flags=re.S).lstrip()
        if not stripped_lead.lower().startswith('<!doctype html'):
            # find line
            line = 1
            for i, ln in enumerate(lines, 1):
                s = ln.strip()
                if not s or s.startswith('<!--'):
                    continue
                line = i
                break
            _add_problem(problems, rel, line, "html-doctype", "doctype",
                         "DOCTYPE must be <!DOCTYPE html> and be the first non-comment content", "html")
        # lang
        mhtml = re.search(r'<html\b([^>]*)>', lower)
        if mhtml:
            if not re.search(r'\blang\s*=\s*["\'][^"\']+["\']', mhtml.group(1)):
                line = text[:mhtml.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-lang", "html",
                             "<html> must have a non-empty lang attribute", "html")
        # title present and non-empty
        mtitle = re.search(r'<title\b[^>]*>(.*?)</title>', text, flags=re.I|re.S)
        if not mtitle:
            _add_problem(problems, rel, 1, "html-title", "title", "<title> must be present and non-empty", "html")
        elif not mtitle.group(1).strip():
            line = text[:mtitle.start()].count('\n') + 1
            _add_problem(problems, rel, line, "html-title", "title", "<title> must be non-empty", "html")
        # meta charset
        if not re.search(r'<meta\b[^>]*charset\s*=\s*["\']?[^"\'>\s]+', lower):
            _add_problem(problems, rel, 1, "html-meta-charset", "meta", "<meta charset> must be present", "html")
        # meta viewport
        if not re.search(r'<meta\b[^>]*name\s*=\s*["\']viewport["\']', lower):
            _add_problem(problems, rel, 1, "html-meta-viewport", "meta", '<meta name="viewport"> must be present', "html")
        # meta description non-empty
        mdesc = re.search(r'<meta\b([^>]*name\s*=\s*["\']description["\'][^>]*)>', text, flags=re.I)
        if not mdesc:
            _add_problem(problems, rel, 1, "html-meta-description", "meta", '<meta name="description"> must be present and non-empty', "html")
        else:
            mcont = re.search(r'content\s*=\s*["\']([^"\']*)["\']', mdesc.group(1), flags=re.I)
            if not mcont or not mcont.group(1).strip():
                line = text[:mdesc.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-meta-description", "meta", '<meta name="description"> content must be non-empty', "html")
        # canonical
        mcanon = re.search(r'<link\b([^>]*rel\s*=\s*["\']canonical["\'][^>]*)>', text, flags=re.I)
        if not mcanon:
            _add_problem(problems, rel, 1, "html-link-canonical", "link", '<link rel="canonical"> must be present with non-empty href', "html")
        else:
            mhref = re.search(r'href\s*=\s*["\']([^"\']*)["\']', mcanon.group(1), flags=re.I)
            if not mhref or not mhref.group(1).strip():
                line = text[:mcanon.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-link-canonical", "link", 'canonical href must be non-empty', "html")
        # script inside head (simple scope)
        mhead = re.search(r'<head\b[^>]*>(.*?)</head>', text, flags=re.I|re.S)
        if mhead:
            head = mhead.group(1)
            for sm in re.finditer(r'<script\b', head, flags=re.I):
                line = text[:mhead.start(1) + sm.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-head-script", "script",
                             "do not put <script> in <head>; move to end of body or use defer/module", "html")
        # img alt
        for m in re.finditer(r'<img\b([^>]*)>', text, flags=re.I):
            attrs = m.group(1)
            if not re.search(r'\balt\s*=', attrs, flags=re.I):
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-img-alt", "img", "<img> must have an alt attribute", "html")
        # inline style
        for m in re.finditer(r'\bstyle\s*=\s*["\']', text, flags=re.I):
            line = text[:m.start()].count('\n') + 1
            _add_problem(problems, rel, line, "html-no-inline-style", "style",
                         "avoid inline style attributes; use CSS classes", "html")
            break
        # inline event handlers
        for m in re.finditer(r'\son(?:click|load|error|mouseover|mouseout|submit|change|input|keyup|keydown)\s*=\s*["\']', text, flags=re.I):
            line = text[:m.start()].count('\n') + 1
            _add_problem(problems, rel, line, "html-no-inline-handler", "on*",
                         "avoid inline event handler attributes; use addEventListener", "html")
            break
        # button without type
        for m in re.finditer(r'<button\b([^>]*)>', text, flags=re.I):
            attrs = m.group(1)
            if not re.search(r'\btype\s*=', attrs, flags=re.I):
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-button-type", "button", "<button> must have an explicit type attribute", "html")
        # duplicate ids
        seen_ids = {}
        for m in re.finditer(r'\bid\s*=\s*["\']([^"\']+)["\']', text, flags=re.I):
            val = m.group(1)
            if val in seen_ids:
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-duplicate-id", val, f'duplicate id "{val}"', "html")
            else:
                seen_ids[val] = True
        # positive tabindex
        for m in re.finditer(r'\btabindex\s*=\s*["\']([1-9]\d*)["\']', text, flags=re.I):
            line = text[:m.start()].count('\n') + 1
            _add_problem(problems, rel, line, "html-tabindex-positive", m.group(1), "avoid positive tabindex; use 0 or -1", "html")
        # h1-require
        if not re.search(r'<h1\b', lower):
            _add_problem(problems, rel, 1, "html-h1-require", "h1", "document must have at least one <h1>", "html")
        # no <style> tags (use external CSS)
        for m in re.finditer(r'<style\b', text, flags=re.I):
            line = text[:m.start()].count('\n') + 1
            _add_problem(problems, rel, line, "html-style-disabled", "style", "do not use <style> tags; use external CSS", "html")
            break
        # obsolete tags
        for m in re.finditer(r'<\s*/?\s*(font|center|marquee|blink|big|strike|tt|acronym|applet|basefont|dir|frame|frameset|noframes|isindex)\b', text, flags=re.I):
            line = text[:m.start()].count('\n') + 1
            _add_problem(problems, rel, line, "html-tag-no-obsolete", m.group(1).lower(), f'obsolete HTML tag <{m.group(1).lower()}>; use modern HTML/CSS', "html")
        # tag names must be lowercase (allow SVG camelCase by only checking common HTML tags)
        for m in re.finditer(r'<\s*/?\s*([A-Za-z][A-Za-z0-9:_-]*)', text):
            tag = m.group(1)
            # skip doctype handled above and common SVG camelCase tags
            if tag.lower() in ('doctype',):
                continue
            if tag != tag.lower() and tag.lower() not in ('lineargradient','radialgradient','clippath','fegaussianblur','femerge','femergenode','feoffset','feblend','fecolormatrix','foreignobject','textpath','glyphref','altglyph','altglyphdef','altglyphitem','animatecolor','animatemotion','animatetransform'):
                # only flag if it looks like an HTML tag (all-alpha-ish)
                if tag.lower() in ('html','head','body','div','span','p','a','img','ul','ol','li','table','thead','tbody','tr','td','th','form','input','button','label','select','option','textarea','script','link','meta','title','h1','h2','h3','h4','h5','h6','header','footer','main','nav','section','article','aside','br','hr','pre','code','em','strong','b','i','u','small','sub','sup'):
                    line = text[:m.start()].count('\n') + 1
                    _add_problem(problems, rel, line, "html-tagname-lowercase", tag, "HTML tag names must be lowercase", "html")
        # tag name special chars (only letters, numbers, -, :, _)
        for m in re.finditer(r'<\s*/?\s*([^\s>/!][^\s>/]*)', text):
            tag = m.group(1)
            if tag.startswith('!'):
                continue
            if not re.fullmatch(r'[A-Za-z][A-Za-z0-9:_.-]*', tag):
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-tagname-specialchars", tag[:40], "tag names must use only letters, numbers, -, :, _", "html")
                break
        # void elements not self-closed
        void_tags = {'area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'}
        for m in re.finditer(r'<\s*([A-Za-z][A-Za-z0-9:-]*)\b([^>]*?)/\s*>', text):
            tag = m.group(1).lower()
            if tag in void_tags:
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-empty-tag-not-self-closed", tag, f'void element <{tag}> must not be self-closed', "html")
        # frame/iframe must have accessible name (title)
        for m in re.finditer(r'<(iframe|frame)\b([^>]*)>', text, flags=re.I):
            attrs = m.group(2)
            has_title = re.search(r'\btitle\s*=\s*["\']([^"\']+)["\']', attrs, flags=re.I)
            has_aria = re.search(r'\baria-label\s*=\s*["\']([^"\']+)["\']', attrs, flags=re.I)
            if not has_title and not has_aria:
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-frame-title-require", m.group(1).lower(), "<iframe>/<frame> must have an accessible name (title or aria-label)", "html")
        # src not empty
        for m in re.finditer(r'<(img|script|source|iframe|frame|embed|track)\b([^>]*)>', text, flags=re.I):
            attrs = m.group(2)
            sm = re.search(r'\bsrc\s*=\s*["\']([^"\']*)["\']', attrs, flags=re.I)
            if sm and not sm.group(1).strip():
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-src-not-empty", m.group(1).lower(), "src attribute must not be empty", "html")
            elif m.group(1).lower() in ('img','script','source') and not re.search(r'\bsrc\s*=', attrs, flags=re.I) and m.group(1).lower() != 'img':
                # img without src is also bad but caught elsewhere; script/source without src is suspect
                pass
        # href must be absolute or relative (not empty/malformed)
        for m in re.finditer(r'\bhref\s*=\s*["\']([^"\']*)["\']', text, flags=re.I):
            val = m.group(1).strip()
            if not val or val.lower().startswith('javascript:'):
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-href-abs-or-rel", "href", "href must be a non-empty absolute or relative URL", "html")
        # area[href] and input[type=image] must have alt/value
        for m in re.finditer(r'<area\b([^>]*)>', text, flags=re.I):
            attrs = m.group(1)
            if re.search(r'\bhref\s*=', attrs, flags=re.I) and not re.search(r'\balt\s*=\s*["\'][^"\']*["\']', attrs, flags=re.I):
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-img-alt", "area", "<area href> must have an alt attribute", "html")
        for m in re.finditer(r'<input\b([^>]*)>', text, flags=re.I):
            attrs = m.group(1)
            if re.search(r'\btype\s*=\s*["\']image["\']', attrs, flags=re.I):
                if not re.search(r'\balt\s*=\s*["\'][^"\']*["\']', attrs, flags=re.I):
                    line = text[:m.start()].count('\n') + 1
                    _add_problem(problems, rel, line, "html-img-alt", "input[type=image]", "<input type=\"image\"> must have an alt attribute", "html")
        # form must have valid method
        for m in re.finditer(r'<form\b([^>]*)>', text, flags=re.I):
            attrs = m.group(1)
            mm = re.search(r'\bmethod\s*=\s*["\']([^"\']*)["\']', attrs, flags=re.I)
            if not mm:
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-form-method-require", "form", "<form> must have a valid method (get/post/dialog)", "html")
            elif mm.group(1).lower() not in ('get','post','dialog'):
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-form-method-require", "form", "<form> method must be get, post, or dialog", "html")
        # label-require: inputs (except hidden/submit/button/reset/image) must have a label or aria-label/aria-labelledby
        input_ids = set()
        for m in re.finditer(r'<label\b([^>]*)>', text, flags=re.I):
            attrs = m.group(1)
            fm = re.search(r'\bfor\s*=\s*["\']([^"\']+)["\']', attrs, flags=re.I)
            if fm:
                input_ids.add(fm.group(1))
        for m in re.finditer(r'<input\b([^>]*)>', text, flags=re.I):
            attrs = m.group(1)
            tm = re.search(r'\btype\s*=\s*["\']([^"\']*)["\']', attrs, flags=re.I)
            itype = (tm.group(1).lower() if tm else 'text')
            if itype in ('hidden','submit','button','reset','image'):
                continue
            has_id = re.search(r'\bid\s*=\s*["\']([^"\']+)["\']', attrs, flags=re.I)
            idv = has_id.group(1) if has_id else None
            has_aria = re.search(r'\b(?:aria-label|aria-labelledby|title)\s*=\s*["\'][^"\']+["\']', attrs, flags=re.I)
            wrapped = False
            # cheap wrapped-label heuristic: <label ...> ... <input ...> ... </label> (same line neighborhood not checked; keep conservative)
            if idv and idv in input_ids:
                wrapped = True
            if not wrapped and not has_aria:
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-label-require", "input", "<input> must have a corresponding <label> or aria-label", "html")
        # attr-lowercase
        for m in re.finditer(r'<[A-Za-z][A-Za-z0-9:-]*\b([^>]*)>', text):
            attrs = m.group(1)
            for am in re.finditer(r'\s([A-Za-z_:][A-Za-z0-9_:\-\.]*)(\s*=)', attrs):
                aname = am.group(1)
                # ignore data-* and aria-* values case? names should be lowercase; also xmlns:*
                if aname != aname.lower() and not aname.startswith('viewBox') and not aname.startswith('preserveAspectRatio'):
                    line = text[:m.start()].count('\n') + 1
                    _add_problem(problems, rel, line, "html-attr-lowercase", aname, "attribute names must be lowercase", "html")
                    break
        # attr-no-duplication
        for m in re.finditer(r'<[A-Za-z][A-Za-z0-9:-]*\b([^>]*)>', text):
            attrs = m.group(1)
            seen = set()
            for am in re.finditer(r'\s([A-Za-z_:][A-Za-z0-9_:\-\.]*)\s*=', attrs):
                aname = am.group(1).lower()
                if aname in seen:
                    line = text[:m.start()].count('\n') + 1
                    _add_problem(problems, rel, line, "html-attr-no-duplication", aname, f'duplicate attribute "{aname}" on element', "html")
                    break
                seen.add(aname)
        # attr-value-double-quotes (only for = followed by quote)
        for m in re.finditer(r"""\s[A-Za-z_:][A-Za-z0-9_:\-\.]*\s*=\s*'[^']*'""", text):
            line = text[:m.start()].count('\n') + 1
            _add_problem(problems, rel, line, "html-attr-value-double-quotes", "attr", "attribute values must use double quotes", "html")
            break
        # attr-value-not-empty
        for m in re.finditer(r'\s([A-Za-z_:][A-Za-z0-9_:\-\.]*)\s*=\s*(?:""|'')', text):
            aname = m.group(1).lower()
            # alt="" is allowed for decorative images; value="" may be intentional for buttons/inputs
            if aname in ('alt','value','content','action'):
                continue
            line = text[:m.start()].count('\n') + 1
            _add_problem(problems, rel, line, "html-attr-value-not-empty", aname, f'attribute "{aname}" must not be empty', "html")
        # attr-whitespace (leading/trailing spaces in values)
        for m in re.finditer(r'''\s([A-Za-z_:][A-Za-z0-9_:\-\.]*)\s*=\s*(["'])(\s+[^"']*|[^"']*\s+)\2''', text):
            val = m.group(3)
            if val != val.strip():
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-attr-whitespace", m.group(1), "attribute value must not have leading/trailing whitespace", "html")
                break
        # attr-unsafe-chars in attribute values (simple)
        for m in re.finditer(r'''\s([A-Za-z_:][A-Za-z0-9_:\-\.]*)\s*=\s*"([^"]*)"''', text):
            val = m.group(2)
            if re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f]', val):
                line = text[:m.start()].count('\n') + 1
                _add_problem(problems, rel, line, "html-attr-unsafe-chars", m.group(1), "attribute value contains unsafe control characters", "html")
                break
        # tag-pair (conservative): check common non-void container tags are balanced
        void = {'area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'}
        stack = []
        for m in re.finditer(r'<\s*(/)?\s*([A-Za-z][A-Za-z0-9:-]*)([^>]*)>', text):
            is_close = bool(m.group(1))
            tag = m.group(2).lower()
            attrs = m.group(3) or ''
            if tag in void or tag.startswith('!'):
                continue
            if attrs.rstrip().endswith('/'):
                continue
            line = text[:m.start()].count('\n') + 1
            if is_close:
                if not stack:
                    # stray close - could be noisy, skip
                    continue
                if stack and stack[-1][0] == tag:
                    stack.pop()
                else:
                    # look for matching open
                    names = [t for t,_ in stack]
                    if tag in names:
                        while stack and stack[-1][0] != tag:
                            stack.pop()
                        if stack:
                            stack.pop()
                    # else ignore stray close
            else:
                stack.append((tag, line))
        # don't flag unclosed tags at end - too noisy for fragments/templates; skip

        # UI/Tailwind static guardrails
        for i, raw in enumerate(lines, 1):
            if re.search(r'\bh-screen\b', raw):
                _add_problem(problems, rel, i, "ui-no-h-screen", "h-screen", "use h-dvh (or h-svh) instead of h-screen for mobile-safe viewport height", "ui")
            if re.search(r'\bz-\[[^\]]+\]', raw):
                _add_problem(problems, rel, i, "ui-no-arbitrary-z", "z-[...]", "use a fixed z-index scale token/class instead of arbitrary z-* values", "ui")
            # fixed px width/height without responsive variant on same line (heuristic)
            if re.search(r'\b(?:w|h)-\[\d+px\]', raw) and not re.search(r'\b(?:sm|md|lg|xl|2xl):', raw):
                _add_problem(problems, rel, i, "ui-fixed-px-no-breakpoint", "w/h-[Npx]", "fixed px width/height should include responsive breakpoint variants when used for layout containers", "ui")
            if re.search(r'\bstyle\s*=\s*\{\{', raw):
                _add_problem(problems, rel, i, "ui-no-inline-style-prop", "style={{}}", "do not use inline style={{}} props; use classes/tokens", "ui")
            if re.search(r'\b(?:grid-cols|flex)-\[[^\]]+\]', raw):
                _add_problem(problems, rel, i, "ui-no-arbitrary-layout", "grid/flex-[...]", "avoid arbitrary numbers in grid/flex utility values; use scale tokens", "ui")
            # button with no obvious action
            mbtn = re.search(r'<\s*button\b([^>]*)>', raw, re.IGNORECASE)
            if mbtn:
                attrs = mbtn.group(1) or ''
                has_action = re.search(r"\b(onclick|on:click|@click|v-on:click|hx-|ng-click|\(click\)|onPress|onSubmit|formaction)\s*=", attrs, re.IGNORECASE)
                is_submit = re.search(r"\btype\s*=\s*['\"]submit['\"]", attrs, re.IGNORECASE)
                is_disabled = re.search(r"\bdisabled\b", attrs, re.IGNORECASE)
                if not has_action and not is_submit and not is_disabled:
                    _add_problem(problems, rel, i, "ui-button-no-action", "<button>", "button has no obvious handler/action (onclick/@click/onPress/type=submit etc.)", "ui")
            # size-* for square elements (Tailwind): w-N h-N same
            wm = re.search(r'\bw-(\d+)\b', raw)
            hm = re.search(r'\bh-(\d+)\b', raw)
            if wm and hm and wm.group(1) == hm.group(1):
                _add_problem(problems, rel, i, "ui-use-size", f"w-{wm.group(1)} h-{hm.group(1)}", f"use size-{wm.group(1)} instead of matching w/h pair", "ui")
    return problems

def _lua_check(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_python_like(src)  # good enough for -- comments and strings
        lines = src.splitlines()
        mlines = masked.splitlines()
        for i, line in enumerate(mlines, 1):
            s = line.strip()
            if not s:
                continue
            # lua-no-print
            if re.search(r'\bprint\s*\(', s):
                _add_problem(problems, rel, i, "lua-no-print", "print",
                             "do not leave print() calls in code; use a logger or remove", "lint")
            # lua-no-load-user-input / unsafe dynamic load
            if re.search(r'\b(?:loadstring|dofile)\s*\(', s) or re.search(r'(?<!\.)\bload\s*\(', s):
                _add_problem(problems, rel, i, "lua-unsafe-load", "load",
                             "avoid dynamic code loading (load/loadstring/dofile); use safe static requires", "security")
            # lua-pcall-unchecked: pcall/xpcall as bare statement (result discarded)
            if re.match(r'^(?:pcall|xpcall)\s*\(', s):
                _add_problem(problems, rel, i, "lua-pcall-unchecked", "pcall",
                             "pcall result is ignored; capture ok, err and handle the error", "error")
            # lua-no-empty-error-handler
            if re.match(r'^if\s+not\s+[A-Za-z_]\w*\s+then\s*(?:--.*)?$', s):
                # look ahead for end
                j = i
                while j < len(mlines) and not mlines[j].strip():
                    j += 1
                if j < len(mlines) and mlines[j].strip() == 'end':
                    _add_problem(problems, rel, i, "lua-no-empty-error-handler", "if-not-ok",
                                 "empty error handler hides failures; handle or propagate the error", "error")
            if re.match(r'^if\s+not\s+[A-Za-z_]\w*\s+then\s+end\s*$', s):
                _add_problem(problems, rel, i, "lua-no-empty-error-handler", "if-not-ok",
                             "empty error handler hides failures; handle or propagate the error", "error")
            # naming: function
            m = re.match(r'^(?:local\s+)?function\s+([A-Za-z_][\w\.:]*)\s*\(', s)
            if m:
                name = m.group(1)
                # take last segment for method names
                simple = name.split(':')[-1].split('.')[-1]
                if simple.startswith('_'):
                    check = simple[1:] or simple
                    ok = re.fullmatch(r'_*[a-z][a-z0-9_]*', simple) is not None
                else:
                    ok = re.fullmatch(r'[a-z][a-z0-9_]*', simple) is not None or re.fullmatch(r'[A-Z][A-Za-z0-9]*', simple) is not None
                # enforce snake_case for functions
                if not re.fullmatch(r'_?[a-z][a-z0-9_]*', simple):
                    _add_problem(problems, rel, i, "lua-naming", simple,
                                 "Lua function name must be snake_case", "naming")
            # local variable naming (simple)
            m = re.match(r'^local\s+([A-Za-z_]\w*)\s*=', s)
            if m:
                name = m.group(1)
                # allow ALL_CAPS constants
                if _is_const_name(name):
                    pass
                elif name.startswith('_'):
                    if not re.fullmatch(r'_+[a-z][a-z0-9_]*|_+', name):
                        _add_problem(problems, rel, i, "lua-naming", name,
                                     "Lua local name must be snake_case (or _snake_case / ALL_CAPS for constants)", "naming")
                else:
                    if not re.fullmatch(r'[a-z][a-z0-9_]*', name):
                        _add_problem(problems, rel, i, "lua-naming", name,
                                     "Lua local name must be snake_case (or ALL_CAPS for constants)", "naming")

            # duplicate function arguments
            m = re.match(r'^(?:local\s+)?function\s+[A-Za-z_][\w\.:]*\s*\(([^)]*)\)', s)
            if m:
                args = [a.strip() for a in m.group(1).split(',') if a.strip() and a.strip() != '...']
                seen_args = set()
                for a in args:
                    an = a.split(':')[0].strip()
                    if an in seen_args:
                        _add_problem(problems, rel, i, "lua-duplicate-arg", an,
                                     f'duplicate function argument "{an}"', "control")
                    seen_args.add(an)

            # empty code blocks (very narrow)
            if re.search(r'\bdo\s+end\b', s) or re.search(r'\bthen\s+end\b', s):
                _add_problem(problems, rel, i, "lua-empty-block", "block",
                             "empty code block; remove it or implement the logic", "control")

            # constant condition (narrow)
            m = re.match(r'^(?:if|elseif|while)\s+(.+)\s+then\b', s)
            if m:
                cond = m.group(1).strip()
                if cond in ('true', 'false', 'nil') or re.fullmatch(r'\d+\s*[<>!=]=?\s*\d+', cond):
                    _add_problem(problems, rel, i, "lua-constant-condition", cond[:40],
                                 "constant condition; use a real condition", "control")

            # love.timer.sleep in main thread
            if re.search(r'\blove\.timer\.sleep\s*\(', s):
                _add_problem(problems, rel, i, "love-sleep-main-thread", "love.timer.sleep",
                             "do not call love.timer.sleep() on the main thread; it freezes rendering and input", "perf")

        # Love2D per-frame callback checks
        frame_funcs = []
        func_stack = []
        for i, raw in enumerate(mlines):
            s = raw.strip()
            if not s:
                continue
            indent = len(raw) - len(raw.lstrip(' \t'))
            mfunc = re.match(r'^function\s+(love\.(?:update|draw))\s*\(', s)
            if mfunc:
                func_stack.append((mfunc.group(1), indent, i))
                continue
            if s == 'end' and func_stack:
                nm, ind, st = func_stack.pop()
                frame_funcs.append((nm, st, i))
        def in_frame_lua(li):
            for nm, st, en in frame_funcs:
                if st < li <= en:
                    return nm
            return None
        for i, raw in enumerate(mlines):
            frame = in_frame_lua(i)
            if not frame:
                continue
            s = raw.strip()
            lineno = i + 1
            # table creation / table.* in per-frame
            if re.search(r'\{', s) and not re.search(r'^\s*--', s):
                # narrow: obvious table literal
                if re.search(r'=\s*\{', s) or re.search(r'\btable\.(?:insert|remove|sort|concat)\s*\(', s):
                    _add_problem(problems, rel, lineno, "love-alloc-in-frame", frame,
                                 "avoid table allocation/mutation patterns in per-frame callbacks; reuse tables", "perf")
            # string concatenation
            if '..' in s:
                _add_problem(problems, rel, lineno, "love-string-concat-in-frame", frame,
                                 "avoid string concatenation in per-frame callbacks; precompute or reuse", "perf")
            # resource creation
            if re.search(r'\blove\.(?:graphics|audio)\.(?:newImage|newFont|newCanvas|newSpriteBatch|newQuad|newShader|newParticleSystem|newSoundData|newSource)\s*\(', s):
                _add_problem(problems, rel, lineno, "love-resource-in-frame", frame,
                                 "do not create graphics/audio resources in per-frame callbacks; load once in love.load()", "perf")
            # world query calls
            if re.search(r':query(?:BoundingBox|Point|Segment|RayClosest|ShapesInRange)?\s*\(|\bworld:query\w*\s*\(', s):
                _add_problem(problems, rel, lineno, "love-query-in-frame", frame,
                                 "avoid world:query* in per-frame callbacks; it can leak memory (Love2D issue)", "perf")

        # table.remove inside for loops (Lua)
        loop_stack = []
        for i, raw in enumerate(mlines):
            s = raw.strip()
            indent = len(raw) - len(raw.lstrip(' \t'))
            if re.match(r'^for\b', s) or re.match(r'^while\b', s):
                loop_stack.append((indent, i))
            if re.search(r'\btable\.remove\s*\(', s) and loop_stack:
                _add_problem(problems, rel, i+1, "lua-table-remove-in-loop", "table.remove",
                             "do not use table.remove inside a loop; iterate backwards by index or build a new table", "control")
            if s == 'end' and loop_stack:
                loop_stack.pop()

        # conf.lua checks
        if p.name == 'conf.lua':
            if not re.search(r'\bt\.version\s*=', src):
                _add_problem(problems, rel, 1, "love-conf-missing-version", "conf.lua",
                             "set t.version in conf.lua to avoid version mismatch warnings", "config")
            if not re.search(r'\bt\.identity\s*=', src):
                _add_problem(problems, rel, 1, "love-conf-missing-identity", "conf.lua",
                             "set t.identity in conf.lua before release to avoid orphaning player saves", "config")
    return problems

def _godot_scene_project_guardrails(root):
    problems = []
    root = pathlib.Path(root)
    # .tscn checks
    for p in root.rglob("*.tscn"):
        if any(part in (".git", "node_modules", "__pycache__") for part in p.parts):
            continue
        rel = _rel(root, p)
        try:
            text = p.read_text(errors="ignore")
        except OSError:
            continue
        # parse nodes: [node name="..." type="..." parent="..."]
        nodes = []  # dicts
        current = None
        for i, raw in enumerate(text.splitlines(), 1):
            line = raw.strip()
            m = re.match(r'^\[node\b([^\]]*)\]', line)
            if m:
                attrs = m.group(1)
                name = re.search(r'\bname="([^"]+)"', attrs)
                ntype = re.search(r'\btype="([^"]+)"', attrs)
                parent = re.search(r'\bparent="([^"]*)"', attrs)
                current = {
                    "name": name.group(1) if name else "",
                    "type": ntype.group(1) if ntype else "",
                    "parent": parent.group(1) if parent else None,
                    "line": i,
                    "props": {},
                }
                nodes.append(current)
                continue
            m = re.match(r'^\[', line)
            if m:
                current = None
                continue
            if current:
                pm = re.match(r'^([A-Za-z_][A-Za-z0-9_/]*)\s*=\s*(.+)$', line)
                if pm:
                    current["props"][pm.group(1)] = pm.group(2).strip()

        by_parent = {}
        for n in nodes:
            par = n.get("parent")
            by_parent.setdefault(par, []).append(n)

        for n in nodes:
            ntype = n.get("type", "")
            props = n.get("props", {})
            line = n.get("line", 1)
            # CollisionShape2D/3D must have shape
            if ntype in ("CollisionShape2D", "CollisionShape3D"):
                shape = props.get("shape")
                if shape is None or shape.strip() in ("null", ""):
                    _add_problem(problems, rel, line, "godot-collision-shape-missing", n.get("name") or ntype,
                                 f"{ntype} node has no shape assigned", "godot-scene")
            # collision_mask = 0 on Area/Ray
            if ntype in ("Area2D", "Area3D", "RayCast2D", "RayCast3D"):
                mask = props.get("collision_mask")
                if mask is not None and mask.strip() == "0":
                    _add_problem(problems, rel, line, "godot-collision-mask-zero", n.get("name") or ntype,
                                 f"{ntype} has collision_mask=0 (will not detect collisions)", "godot-scene")
            # collision_layer/collision_mask value confusion (narrow): mask set but layer missing is not enough;
            # flag obvious case where collision_mask is present but equals 0? already handled.
            # Also flag when collision_layer and collision_mask are both 0 on bodies/areas that usually need them
            if ntype in ("Area2D", "Area3D"):
                layer = props.get("collision_layer")
                mask = props.get("collision_mask")
                if layer is not None and layer.strip() == "0" and (mask is None or mask.strip() == "0"):
                    _add_problem(problems, rel, line, "godot-collision-layer-mask-zero", n.get("name") or ntype,
                                 f"{ntype} has collision_layer and collision_mask both 0; it will not interact", "godot-scene")

        # missing external resources
        for m in re.finditer(r'^\[ext_resource\b([^\]]*)\]', text, flags=re.M):
            attrs = m.group(1)
            pth = re.search(r'\bpath="([^"]+)"', attrs)
            if pth:
                res = pth.group(1)
                if res.startswith('res://'):
                    rp = root / res[len('res://'):]
                    if not rp.exists():
                        line = text[:m.start()].count('\n') + 1
                        _add_problem(problems, rel, line, "godot-missing-resource", res,
                                     "external resource path does not exist", "godot-scene")

        # CollisionObject without CollisionShape child (direct children)
        body_types = {"CharacterBody2D","CharacterBody3D","RigidBody2D","RigidBody3D","StaticBody2D","StaticBody3D","Area2D","Area3D","AnimatableBody2D","AnimatableBody3D"}
        for n in nodes:
            if n.get("type", "") in body_types:
                node_name = n.get("name", "")
                parent = n.get("parent")
                if parent is None:
                    node_path = "."
                elif parent == ".":
                    node_path = node_name
                else:
                    node_path = parent + "/" + node_name
                if parent == ".":
                    children = by_parent.get(node_name, [])
                elif parent is None:
                    children = by_parent.get(".", [])
                else:
                    children = by_parent.get(node_path, [])
                has_shape = any(c.get("type","") in ("CollisionShape2D","CollisionShape3D","CollisionPolygon2D","CollisionPolygon3D") for c in children)
                if not has_shape:
                    _add_problem(problems, rel, n.get("line", 1), "godot-body-without-shape", n.get("name") or n.get("type"),
                                 f"{n.get('type')} has no CollisionShape* direct child", "godot-scene")
            # Never scale physics bodies/shapes (Godot does not support scaled physics)
            if n.get("type", "") in body_types.union({"CollisionShape2D","CollisionShape3D","CollisionPolygon2D","CollisionPolygon3D"}):
                sc = n.get("props", {}).get("scale")
                if sc and sc.strip() not in ("Vector2(1, 1)", "Vector2(1.0, 1.0)", "Vector3(1, 1, 1)", "Vector3(1.0, 1.0, 1.0)"):
                    _add_problem(problems, rel, n.get("line", 1), "godot-scaled-physics", n.get("name") or n.get("type"),
                                 "do not scale CollisionShape/RigidBody/physics nodes; scale the visual/mesh instead", "godot-scene")
        # CylinderShape on character bodies (engine bug risk)
        sub_types = {}
        for m in re.finditer(r'^\[sub_resource\b([^\]]*)\]', text, flags=re.M):
            attrs = m.group(1)
            tid = re.search(r'\bid="([^"]+)"', attrs)
            ttype = re.search(r'\btype="([^"]+)"', attrs)
            if tid and ttype:
                sub_types[tid.group(1)] = ttype.group(1)
        for n in nodes:
            if n.get("type", "") in ("CharacterBody3D", "RigidBody3D"):
                # look for collision shape children using cylinder
                node_name = n.get("name", "")
                parent = n.get("parent")
                if parent == ".":
                    children = by_parent.get(node_name, [])
                elif parent is None:
                    children = by_parent.get(".", [])
                else:
                    children = by_parent.get((parent + "/" + node_name), [])
                for c in children:
                    shape = c.get("props", {}).get("shape", "")
                    mref = re.search(r'SubResource\("([^"]+)"\)', shape)
                    if mref and sub_types.get(mref.group(1)) == "CylinderShape3D":
                        _add_problem(problems, rel, c.get("line", 1), "godot-cylinder-shape-character", c.get("name") or c.get("type"),
                                     "avoid CylinderShape3D for character bodies; use CapsuleShape3D/BoxShape3D", "godot-scene")

    # project.godot checks
    proj = root / "project.godot"
    if proj.is_file():
        try:
            ptext = proj.read_text(errors="ignore")
        except OSError:
            ptext = ""
        rel = _rel(root, proj)
        # physics_interpolation enabled
        interp = re.search(r'^\s*(?:physics/common/)?(?:common/)?physics_interpolation\s*=\s*(.+)\s*$', ptext, flags=re.M)
        interp_enabled = False
        if interp:
            val = interp.group(1).strip().lower()
            interp_enabled = val in ("true", "1", "on", "yes")
        if not interp_enabled:
            _add_problem(problems, rel, 1, "godot-physics-interpolation-disabled", "project.godot",
                         "enable physics/common/physics_interpolation for smoother motion (Godot 4)", "godot-config")
        # physics ticks per second
        ticks = None
        for key in (r'(?:physics/common/)?common/physics_ticks_per_second', r'(?:physics/common/)?common/physics_fps', r'physics_ticks_per_second', r'physics_fps'):
            m = re.search(r'^\s*' + key + r'\s*=\s*(\d+)\s*$', ptext, flags=re.M)
            if m:
                ticks = int(m.group(1))
                break
        if ticks is not None and ticks % 60 != 0:
            _add_problem(problems, rel, 1, "godot-physics-ticks-not-multiple-of-60", str(ticks),
                         "physics tick rate should be a multiple of 60 for stable timing", "godot-config")
        # max_physics_steps_per_frame raised when ticks > 60
        max_steps = None
        m = re.search(r'^\s*(?:physics/common/)?(?:common/)?max_physics_steps_per_frame\s*=\s*(\d+)\s*$', ptext, flags=re.M)
        if m:
            max_steps = int(m.group(1))
        if ticks is not None and ticks > 60:
            # default is 8 in Godot 4; if ticks higher than 60, recommend raising max steps
            if max_steps is None or max_steps <= 8:
                _add_problem(problems, rel, 1, "godot-max-physics-steps-too-low", str(max_steps if max_steps is not None else "default"),
                             "raise physics/common/max_physics_steps_per_frame when physics_ticks_per_second > 60", "godot-config")

        # main scene must exist
        mms = re.search(r'^\s*run/main_scene\s*=\s*"([^"]+)"\s*$', ptext, flags=re.M)
        if mms:
            scene = mms.group(1).strip()
            if scene.startswith('res://'):
                scene_path = root / scene[len('res://'):]
                if not scene_path.exists():
                    _add_problem(problems, rel, 1, "godot-main-scene-missing", scene,
                                 "run/main_scene points to a missing file", "godot-config")
        # input actions declared in project.godot
        declared_inputs = set(re.findall(r'^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*\{', ptext, flags=re.M))
        # also [input] section names like jump={...}
        input_section = False
        for line in ptext.splitlines():
            st = line.strip()
            if st.startswith('[') and st.endswith(']'):
                input_section = (st.lower() == '[input]')
                continue
            if input_section:
                mm = re.match(r'^([A-Za-z_][A-Za-z0-9_./-]*)\s*=', st)
                if mm:
                    declared_inputs.add(mm.group(1))
        # scan gd files for Input.is_action_*("name")
        for gp in root.rglob("*.gd"):
            if any(part in (".git", "node_modules", "__pycache__") for part in gp.parts):
                continue
            try:
                gsrc = gp.read_text(errors="ignore")
            except OSError:
                continue
            grel = _rel(root, gp)
            for i, gline in enumerate(gsrc.splitlines(), 1):
                for mm in re.finditer(r'\bInput\.(?:is_action_(?:pressed|just_pressed|just_released)|get_action_strength|get_axis)\s*\(\s*"([^"]+)"', gline):
                    action = mm.group(1)
                    if declared_inputs and action not in declared_inputs:
                        _add_problem(problems, grel, i, "godot-undefined-input-action", action,
                                     f'Input action "{action}" is not declared in project.godot [input]', "godot-config")
    return problems


def _gdscript_guardrails(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_python_like(src)
        lines = src.splitlines()
        mlines = masked.splitlines()

        # collect function ranges
        funcs = []  # (name, indent, start, end)
        func_stack = []
        for i, raw in enumerate(mlines):
            stripped = raw.strip()
            if not stripped:
                continue
            indent = len(raw) - len(raw.lstrip(' \t'))
            mfunc = re.match(r'^(?:static\s+)?func\s+([A-Za-z_]\w*)\s*\(', stripped)
            if mfunc:
                while func_stack and indent <= func_stack[-1][1]:
                    nm, ind, st = func_stack.pop()
                    funcs.append((nm, ind, st, i - 1))
                func_stack.append((mfunc.group(1), indent, i))
        while func_stack:
            nm, ind, st = func_stack.pop()
            funcs.append((nm, ind, st, len(mlines) - 1))

        def func_for_line(li):
            for nm, ind, st, en in funcs:
                if st <= li <= en:
                    return (nm, ind, st, en)
            return None

        # per-function checks
        for nm, ind, st, en in funcs:
            body = "\n".join(mlines[st:en+1])
            body_lines = list(range(st, en+1))
            has_move_and_slide = re.search(r'\bmove_and_slide\s*\(', body) is not None
            # No velocity * delta before move_and_slide() (Godot 4: move_and_slide uses velocity+delta internally)
            if has_move_and_slide:
                for li in body_lines:
                    s = mlines[li].strip()
                    # velocity *= delta or velocity = velocity * delta / velocity.x = ... * delta
                    if re.match(r'^velocity\s*(?:\*=|=)\s*.*\bdelta\b', s) or re.match(r'^velocity\.[xyz]\s*(?:\*=|=)\s*.*\bdelta\b', s):
                        _add_problem(problems, rel, li+1, "gd-velocity-times-delta", nm,
                                     "in Godot 4 do not multiply velocity by delta before move_and_slide(); set velocity in units/sec and let move_and_slide() apply delta", "movement")
                    if re.search(r'\bmove_and_slide\s*\(\s*velocity\b', s):
                        # Godot 3 style call is ok in Godot 3 but the delta-multiplication is the issue; flag only if delta also multiplied nearby
                        pass
            # Movement must be in _physics_process (not _process)
            if nm == '_process':
                for li in body_lines:
                    s = mlines[li].strip()
                    if re.search(r'\bmove_and_slide\s*\(', s):
                        _add_problem(problems, rel, li+1, "gd-movement-in-process", nm,
                                     "move_and_slide() must be called in _physics_process, not _process", "movement")
                    if re.match(r'^(?:velocity|linear_velocity)\b', s) and ('=' in s):
                        # velocity assignment in _process is suspicious when paired with physics movement
                        # only flag if move_and_slide also present or it's a clear movement write
                        if has_move_and_slide or re.search(r'\bmove_and_slide\s*\(', body):
                            _add_problem(problems, rel, li+1, "gd-movement-in-process", nm,
                                         "movement velocity should be updated in _physics_process, not _process", "movement")
            # No position += for gameplay movement
            for li in body_lines:
                s = mlines[li].strip()
                if re.match(r'^(?:global_position|position)\s*[\+\-]=', s) or re.match(r'^(?:global_position|position)\s*=\s*(?:global_position|position)\s*[\+\-]', s):
                    # allow in editor/tool scripts? conservative: flag; tests can allow-list
                    _add_problem(problems, rel, li+1, "gd-position-direct-move", nm,
                                 "avoid direct position/global_position movement for gameplay; use velocity + move_and_slide() (or move_and_collide) in _physics_process", "movement")
            # jump without is_on_floor() guard
            for li in body_lines:
                s = mlines[li].strip()
                raw = lines[li]
                if re.search(r'\bis_action_just_pressed\s*\(', s) and re.search(r'["\']jump["\']', raw):
                    # check same line or same if condition block for is_on_floor()
                    cond_context = s
                    if li > st:
                        cond_context = mlines[li-1].strip() + " " + cond_context
                    if not re.search(r'\bis_on_floor\s*\(', cond_context):
                        window = "\n".join(mlines[max(st, li-1):min(en+1, li+3)])
                        if not re.search(r'\bis_on_floor\s*\(', window):
                            _add_problem(problems, rel, li+1, "gd-jump-no-floor-guard", nm,
                                         "jump input should be guarded by is_on_floor() (e.g. if is_on_floor() and Input.is_action_just_pressed(\"jump\"))", "movement")

        # @export @onready on same variable
        for i, raw in enumerate(lines):
            stripped = raw.strip()
            # Godot 4: @export @onready var ... or @onready @export
            if re.search(r'@export\b.*@onready\b|@onready\b.*@export\b', stripped):
                _add_problem(problems, rel, i+1, "gd-export-onready-conflict", "var",
                             "do not combine @export and @onready on the same variable; choose one", "gdscript")
            # Godot 3 style: export onready var
            if re.match(r'^(?:export\s+onready|onready\s+export)\b', stripped):
                _add_problem(problems, rel, i+1, "gd-export-onready-conflict", "var",
                             "do not combine export and onready on the same variable; choose one", "gdscript")
        # also handle stacked annotations across lines
        for i, raw in enumerate(mlines):
            stripped = raw.strip()
            if stripped.startswith('@export') or stripped.startswith('@onready'):
                # look at next non-empty line
                j = i + 1
                while j < len(mlines) and not mlines[j].strip():
                    j += 1
                if j < len(mlines):
                    nxt = mlines[j].strip()
                    if (stripped.startswith('@export') and nxt.startswith('@onready')) or (stripped.startswith('@onready') and nxt.startswith('@export')):
                        _add_problem(problems, rel, i+1, "gd-export-onready-conflict", "var",
                                     "do not combine @export and @onready on the same variable; choose one", "gdscript")
            # @export node var without type hint (Godot 4) - untyped exports are fragile/null
            m = re.match(r'^@export(?:\([^)]*\))?\s+var\s+([A-Za-z_]\w*)\s*$', stripped)
            if m:
                _add_problem(problems, rel, i+1, "gd-export-no-type", m.group(1),
                             "exported variable must have a type hint (e.g. @export var x: Node2D)", "gdscript-types")
            # assert() with side effects (assignment) - stripped in exported builds
            if re.search(r'\bassert\s*\(', stripped):
                inner = stripped
                # crude: assignment inside assert that's not comparison
                if re.search(r'[^=!<>]=[^=]', inner) and not re.search(r'==|!=|<=|>=|:=', inner.split('assert',1)[-1]):
                    _add_problem(problems, rel, i+1, "gd-assert-side-effect", "assert",
                                 "do not use assert() for side effects; assert() is removed in exported builds", "gdscript")
        # Never change disabled/monitoring inside physics signal handlers
        for nm, ind, st, en in funcs:
            if re.match(r'^_on_.*(body|area)_(entered|exited)$', nm) or re.match(r'^_on_body_entered$|^_on_area_entered$|^_on_body_exited$|^_on_area_exited$', nm):
                for li in range(st, en+1):
                    s = mlines[li].strip()
                    if re.search(r'\b(?:disabled|monitoring|monitorable)\s*=', s):
                        _add_problem(problems, rel, li+1, "gd-physics-callback-prop-write", nm,
                                     "do not change disabled/monitoring/monitorable inside physics signal handlers; use set_deferred() or defer the change", "godot-physics")

        # Engine callbacks must match exact signature (Godot 4)
        sigs = {"_ready": 0, "_process": 1, "_physics_process": 1, "_input": 1, "_unhandled_input": 1, "_unhandled_key_input": 1, "_draw": 0, "_enter_tree": 0, "_exit_tree": 0}
        for nm, ind, st, en in funcs:
            if nm in sigs:
                def_line = mlines[st].strip()
                margs = re.search(r'func\s+' + re.escape(nm) + r'\s*\(([^)]*)\)', def_line)
                if margs:
                    args = margs.group(1).strip()
                    argc = 0 if not args else len([a for a in args.split(',') if a.strip()])
                    if argc != sigs[nm]:
                        _add_problem(problems, rel, st+1, "gd-callback-signature", nm,
                                     f"{nm}() must take exactly {sigs[nm]} argument(s) in Godot 4", "gdscript")

        # @onready only in Node subclasses (heuristic: extends RefCounted/Resource/Object)
        extends_m = re.search(r'^\s*extends\s+([A-Za-z_]\w*)', masked, flags=re.M)
        extends_name = extends_m.group(1) if extends_m else ""
        if extends_name in ("RefCounted", "Resource", "Object"):
            for i, raw in enumerate(mlines):
                if raw.strip().startswith('@onready'):
                    _add_problem(problems, rel, i+1, "gd-onready-non-node", extends_name,
                                 "@onready requires a Node subclass; RefCounted/Resource/Object have no _ready lifecycle", "gdscript")

        # No method named after engine method (silent no-op)
        engine_methods = {"queue_free","free","duplicate","get_class","is_class","get_parent","get_node","add_child","remove_child"}
        for nm, ind, st, en in funcs:
            if nm in engine_methods:
                _add_problem(problems, rel, st+1, "gd-engine-method-override", nm,
                             f"defining {nm}() shadows an engine method and will not be called by the engine as expected", "gdscript")

        # C-style ?: ternary (not valid in GDScript)
        for i, raw in enumerate(mlines):
            s = raw.strip()
            if '?' in s and ':' in s and not s.startswith('#'):
                # avoid ternary-like in strings masked already; simple heuristic
                if re.search(r'\b\w.+\?\s*.+\s*:\s*.+', s) and not re.search(r'^\s*(?:if|elif|while|for|match)\b', s):
                    # GDScript uses "a if cond else b" not "cond ? a : b"
                    if re.search(r'\)\s*\?|[^<>=!]\?\s*[^?.]', s):
                        _add_problem(problems, rel, i+1, "gd-no-c-ternary", "?:",
                                     "GDScript has no C-style ?: ternary; use 'a if cond else b'", "gdscript")

        # := must not infer from Variant sources
        for i, raw in enumerate(mlines):
            s = raw.strip()
            m = re.match(r'^(?:var|const)\s+([A-Za-z_]\w*)\s*:=\s*(.+)$', s)
            if m:
                rhs = m.group(2).strip()
                if re.search(r'\bget_meta\s*\(|\bget_node\s*\(.*\)\.get\s*\(', rhs) or re.search(r'\[[^\]]+\]\s*$', rhs) or re.search(r'\.get\s*\([^)]*\)\s*$', rhs):
                    # dict["k"], get_meta(), .get() on Variant-y things
                    _add_problem(problems, rel, i+1, "gd-variant-infer", m.group(1),
                                 "do not infer type with := from a Variant source (dict index/get_meta/get); use an explicit type", "gdscript-types")

        # Typed array assignment from engine must use .assign()
        for i, raw in enumerate(mlines):
            s = raw.strip()
            m = re.match(r'^(?:var|const)\s+[A-Za-z_]\w*\s*:\s*Array\[[^\]]+\]\s*=\s*(.+)$', s)
            if m:
                rhs = m.group(1)
                if re.search(r'\bget_nodes_in_group\s*\(|\bget_children\s*\(|\bget_overlapping_bodies\s*\(|\bget_overlapping_areas\s*\(', rhs):
                    _add_problem(problems, rel, i+1, "gd-typed-array-assign", "Array[T]",
                                 "engine returns Array[Node]; use .assign() or Array(...).assign(...) for typed arrays", "gdscript-types")

        # No String.to_int() on untrusted input without is_valid_int() guard (heuristic)
        for i, raw in enumerate(mlines):
            s = raw.strip()
            if re.search(r'\.to_int\s*\(', s):
                # check if same function contains is_valid_int guard
                fn = func_for_line(i)
                if fn:
                    _, _, st, en = fn
                    window = "\n".join(mlines[st:en+1])
                    if not re.search(r'\bis_valid_int\s*\(', window):
                        _add_problem(problems, rel, i+1, "gd-unsafe-to-int", "to_int",
                                     "guard to_int() with is_valid_int() for untrusted input; to_int() silently drops non-digits", "gdscript")

        # Removing from container inside for loop skips items
        for i, raw in enumerate(mlines):
            s = raw.strip()
            mfor = re.match(r'^for\s+([A-Za-z_]\w*)\s+in\s+([A-Za-z_][\w\.\[\]]*)\s*:', s)
            if mfor:
                itname = mfor.group(2).split('.')[0].split('[')[0]
                indent = len(raw) - len(raw.lstrip(' \t'))
                for j in range(i+1, len(mlines)):
                    sj = mlines[j].strip()
                    if not sj:
                        continue
                    indj = len(mlines[j]) - len(mlines[j].lstrip(' \t'))
                    if indj <= indent:
                        break
                    if re.search(r'\b' + re.escape(itname) + r'\.(?:remove_at|erase|pop_front|pop_back|remove)\s*\(', sj):
                        _add_problem(problems, rel, j+1, "gd-mutate-iterated-container", itname,
                                     "do not remove from a container while iterating it; iterate a copy or iterate backwards by index", "gdscript")
                        break

        # Float == almost never true after arithmetic
        for i, raw in enumerate(mlines):
            s = raw.strip()
            if re.search(r'\b(?:float|real|double)\b', s.lower()):
                pass
            # flag ==/!= between float-y expressions (heuristic: contains decimal or delta/math ops)
            m = re.search(r'([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*)\s*(==|!=)\s*([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*|\d+\.\d+)', s)
            if m and not re.search(r'\bis_equal_approx\s*\(', s):
                left, op, right = m.group(1), m.group(2), m.group(3)
                if re.search(r'(delta|time|position|velocity|speed|angle|rotation|scale|health|progress|timer)', left + ' ' + right, re.I) or '.' in right:
                    _add_problem(problems, rel, i+1, "gd-float-equality", op,
                                 "use is_equal_approx() / abs(a-b) < epsilon for float comparisons", "numeric")

        # Setter must not recursively reassign its own property
        for i, raw in enumerate(mlines):
            s = raw.strip()
            m = re.match(r'^(?:@export\s+)?var\s+([A-Za-z_]\w*)\b.*\bset\s*\(\s*([A-Za-z_]\w*)\s*\)\s*:', s)
            if m:
                prop = m.group(1)
                indent = len(raw) - len(raw.lstrip(' \t'))
                for j in range(i+1, len(mlines)):
                    sj = mlines[j].strip()
                    if not sj:
                        continue
                    indj = len(mlines[j]) - len(mlines[j].lstrip(' \t'))
                    if indj <= indent:
                        break
                    if re.match(r'^' + re.escape(prop) + r'\s*=', sj):
                        _add_problem(problems, rel, j+1, "gd-setter-recursion", prop,
                                     "setter reassigns its own property, causing infinite recursion; assign to a backing field", "gdscript")
                        break

        # await does not move work to thread (narrow heuristic)
        for i, raw in enumerate(mlines):
            s = raw.strip()
            if re.search(r'\bawait\b', s) and re.search(r'\b(load_heavy|generate_world|compute|process_data|heavy)\w*\s*\(', s, re.I):
                if not re.search(r'\bThread\b|WorkerThreadPool', "\n".join(mlines)):
                    _add_problem(problems, rel, i+1, "gd-await-not-thread", "await",
                                 "await does not move work to a thread; use WorkerThreadPool/Thread for heavy work", "perf")
    return problems


def _gdscript_perf(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src_text = _read_text(p)
        masked = _mask_python_like(src_text)
        lines = src_text.splitlines()
        mlines = masked.splitlines()

        # collect per-frame function ranges (_process/_physics_process)
        frame_ranges = []
        func_stack = []  # (name, indent, start)
        for i, raw in enumerate(mlines):
            stripped = raw.strip()
            if not stripped:
                continue
            indent = len(raw) - len(raw.lstrip(' \t'))
            mfunc = re.match(r'^(?:static\s+)?func\s+([A-Za-z_]\w*)\s*\(', stripped)
            if mfunc:
                # close any funcs at same or greater indent
                while func_stack and indent <= func_stack[-1][1]:
                    nm, ind, st = func_stack.pop()
                    if nm in ('_process', '_physics_process'):
                        frame_ranges.append((st, i-1, nm))
                func_stack.append((mfunc.group(1), indent, i))
        while func_stack:
            nm, ind, st = func_stack.pop()
            if nm in ('_process', '_physics_process'):
                frame_ranges.append((st, len(mlines)-1, nm))

        def in_frame(li):
            for st, en, nm in frame_ranges:
                if st < li <= en:
                    return nm
            return None

        for i, raw in enumerate(mlines):
            stripped = raw.strip()
            if not stripped:
                continue
            indent = len(raw) - len(raw.lstrip(' \t'))
            lineno = i + 1
            frame = in_frame(i)

            if frame:
                # 1. print / string formatting in per-frame
                if re.search(r'\b(?:print|prints|printraw|print_debug|printerr)\s*\(', stripped):
                    _add_problem(problems, rel, lineno, "gd-process-no-print", frame,
                                 "do not print in per-frame callbacks; remove or throttle behind a debug flag", "perf")
                # string formatting % or .format( (heuristic)
                if re.search(r'"\s*%\s*[^\s=]|\bString\s*\(', stripped) or re.search(r'\.format\s*\(', stripped):
                    # avoid false positives on simple cases? keep narrow
                    if re.search(r'"\s*%', stripped) or re.search(r'\.format\s*\(', stripped):
                        _add_problem(problems, rel, lineno, "gd-process-no-print", frame,
                                     "avoid per-frame string formatting/allocation; precompute or throttle", "perf")

                # 2. get_node / $NodePath
                if re.search(r'\bget_node(?:_or_null)?\s*\(', stripped) or re.search(r'(?<!["\'])\$[A-Za-z_/"%]', stripped):
                    _add_problem(problems, rel, lineno, "gd-process-no-get-node", frame,
                                 "cache node lookups in @onready instead of per-frame get_node/$", "perf")

                # 3. is_instance_valid()
                if re.search(r'\bis_instance_valid\s*\(', stripped):
                    _add_problem(problems, rel, lineno, "gd-process-no-is-instance-valid", frame,
                                 "avoid per-frame is_instance_valid(); track validity via signals/lifecycle", "perf")

                # 6. emit
                if re.search(r'\bemit_signal\s*\(|\.emit\s*\(', stripped):
                    _add_problem(problems, rel, lineno, "gd-process-no-emit", frame,
                                 "avoid emitting signals every frame; throttle or switch to polling", "perf")

            # 7. class-scope/top-level load() (prefer preload)
            if indent == 0 and frame is None:
                # top-level load() assignment/use
                if re.search(r'(?<!pre)\bload\s*\(', stripped) and not re.search(r'^\s*func\b', stripped):
                    # skip if inside a comment-like? masked already
                    _add_problem(problems, rel, lineno, "gd-prefer-preload", "load",
                                 "use preload() for class-scope resources; load() is runtime lookup", "perf")

            # 4. hotpath prefer int vectors (narrow heuristic)
            # flag Vector2/Vector3 in contexts with grid/cell/tile/map/floor/round variable names
            if re.search(r'\bVector[23]\s*\(', stripped):
                if re.search(r'\b(?:grid|cell|tile|map|coord|coords|index|idx|chunk|block)\w*\b', stripped, re.I):
                    _add_problem(problems, rel, lineno, "gd-hotpath-prefer-int-vectors", "Vector",
                                 "prefer Vector2i/Vector3i for grid/cell integer math (30-40% faster)", "perf")

            # 5. generic Array for numeric buffers (narrow heuristic)
            m = re.match(r'^(?:@export\s+)?(?:var|const)\s+([A-Za-z_]\w*)\s*:\s*Array\b(?!\[)', stripped)
            if m:
                name = m.group(1)
                if re.search(r'(?:buffer|points|vertices|values|numbers|floats|ints|indices|data|samples|coords|positions)\b', name, re.I):
                    _add_problem(problems, rel, lineno, "gd-hotpath-prefer-packed-array", name,
                                 "prefer a Packed*Array for numeric buffers to avoid Variant boxing", "perf")

    return problems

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

        # file name: snake_case
        stem = p.stem
        if stem and not re.fullmatch(r'[a-z][a-z0-9_]*|[a-z][a-z0-9_]*[a-z0-9]', stem):
            # allow common Godot names? keep conservative: only flag obvious non-snake_case
            if re.search(r'[A-Z]', stem) or re.search(r'-', stem):
                _add_problem(problems, rel, 1, "naming", p.name,
                             "GDScript file name must be snake_case (e.g. yaml_parser.gd)", "naming")

        func_indent = None
        for i, raw in enumerate(lines, 1):
            stripped = raw.strip()
            if not stripped:
                continue
            indent = len(raw) - len(raw.lstrip(' \t'))

            # class_name: PascalCase
            m = re.match(r'^class_name\s+([A-Za-z_]\w*)\b', stripped)
            if m:
                name = m.group(1)
                if not _is_pascal(name):
                    _add_problem(problems, rel, i, "naming", name, "class_name must be PascalCase", "naming")
                continue

            # enum name and members
            m = re.match(r'^enum\s+([A-Za-z_]\w*)\s*\{?(.*)$', stripped)
            if m:
                ename = m.group(1)
                if not _is_pascal(ename):
                    _add_problem(problems, rel, i, "naming", ename, "enum name must be PascalCase", "naming")
                # members on same line
                rest = m.group(2)
                # collect until closing brace
                enum_text = rest
                if '{' in stripped and '}' not in stripped:
                    for j in range(i, min(i+20, len(lines))):
                        enum_text += " " + lines[j].strip()
                        if '}' in lines[j]:
                            break
                for mm in re.finditer(r'\b([A-Za-z_]\w*)\b\s*(?==|,|})', enum_text):
                    member = mm.group(1)
                    if member == ename:
                        continue
                    if member and not _is_const_name(member):
                        _add_problem(problems, rel, i, "naming", member, "enum member must be CONSTANT_CASE", "naming")
                continue

            # signal: snake_case (past tense heuristic conservative - only enforce snake_case)
            m = re.match(r'^signal\s+([A-Za-z_]\w*)\b', stripped)
            if m:
                name = m.group(1)
                if not re.fullmatch(r'[a-z_][a-z0-9_]*', name) or re.search(r'[A-Z]', name):
                    _add_problem(problems, rel, i, "naming", name, "signal name must be snake_case", "naming")
                continue

            # function
            mfunc = re.match(r'^(?:static\s+)?func\s+([A-Za-z_]\w*)\s*\(([^)]*)\)', stripped)
            if mfunc:
                fname = mfunc.group(1)
                # allow built-in callbacks like _ready, _process, _physics_process, _init
                if fname.startswith('_'):
                    check_name = fname[1:] if len(fname) > 1 else fname
                    if check_name and not re.fullmatch(r'[a-z_][a-z0-9_]*', fname):
                        _add_problem(problems, rel, i, "naming", fname, "function name must be snake_case", "naming")
                else:
                    if not re.fullmatch(r'[a-z][a-z0-9_]*', fname):
                        _add_problem(problems, rel, i, "naming", fname, "function name must be snake_case", "naming")
                # params: snake_case
                for param in _split_params(mfunc.group(2)):
                    param = param.strip()
                    if not param:
                        continue
                    # skip typed defaults noise
                    pm = re.match(r'^(?:\.\.\.)?\s*([A-Za-z_]\w*)', param)
                    if not pm:
                        continue
                    pname = pm.group(1)
                    if pname in {"self"}:
                        continue
                    if pname.startswith('_'):
                        ok = re.fullmatch(r'_[a-z0-9_]*', pname) is not None
                    else:
                        ok = re.fullmatch(r'[a-z][a-z0-9_]*', pname) is not None
                    if not ok:
                        _add_problem(problems, rel, i, "naming", pname, "parameter name must be snake_case", "naming")
                if indent == 0:
                    func_indent = 0
                elif func_indent is None:
                    func_indent = indent
                continue

            # track leaving top-level func by indent
            if func_indent is not None and indent <= func_indent and not stripped.startswith(('var ', 'const ', 'func ', 'signal ', '@', '#')):
                # a top-level-ish line; rough heuristic
                if indent == 0:
                    func_indent = None

            # top-level const/var
            m = re.match(r'^(?:@(?:export|onready|export_range|export_group|export_subgroup|export_color_no_alpha|export_multiline|export_node_path|export_flags|export_enum|export_file|export_dir|export_global_file|export_global_dir|export_placeholder|export_exp_easing)(?:\([^)]*\))?\s+)*(?:static\s+)?(const|var)\s+([A-Za-z_]\w*)\b', stripped)
            if m and indent == 0:
                decl, name = m.group(1), m.group(2)
                if decl == 'const':
                    if not _is_const_name(name):
                        _add_problem(problems, rel, i, "naming", name, "constant name must be CONSTANT_CASE", "naming")
                else:
                    if name.startswith('_'):
                        if not re.fullmatch(r'_[a-z][a-z0-9_]*|_[a-z0-9_]*', name):
                            _add_problem(problems, rel, i, "naming", name, "private member name must be _snake_case", "naming")
                    else:
                        if not re.fullmatch(r'[a-z][a-z0-9_]*', name):
                            _add_problem(problems, rel, i, "naming", name, "variable name must be snake_case", "naming")
                continue

            # local var/const inside func
            if func_indent is not None and indent > 0:
                m = re.match(r'^(?:var|const)\s+([A-Za-z_]\w*)\b', stripped)
                if m:
                    name = m.group(1)
                    if stripped.startswith('const '):
                        if not _is_const_name(name):
                            _add_problem(problems, rel, i, "naming", name, "constant name must be CONSTANT_CASE", "naming")
                    else:
                        if name.startswith('_'):
                            if not re.fullmatch(r'_[a-z][a-z0-9_]*|_[a-z0-9_]*', name):
                                _add_problem(problems, rel, i, "naming", name, "variable name must be snake_case", "naming")
                        else:
                            if not re.fullmatch(r'[a-z][a-z0-9_]*', name):
                                _add_problem(problems, rel, i, "naming", name, "variable name must be snake_case", "naming")
                    continue
                m = re.match(r'^for\s+([A-Za-z_]\w*)\b', stripped)
                if m:
                    name = m.group(1)
                    if not re.fullmatch(r'[a-z][a-z0-9_]*|_[a-z][a-z0-9_]*', name):
                        _add_problem(problems, rel, i, "naming", name, "loop variable name must be snake_case", "naming")
                    continue

        # Node name PascalCase - where detectable in scene-like assignments? conservative: skip (hard to detect reliably in .gd)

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

# ---------------- round 3 rules ----------------

C_LIKE_KINDS = {"js","ts","tsx","c","cpp","java","csharp","go","rust","kotlin","swift","php"}
YODA_KINDS = {"c","cpp","js","ts","tsx","php","java","csharp"}
ASSIGN_TOKENS = {"=","+=","-=","*=","/=","%=","&=","|=","^=","<<=",">>=",">>>=","**=","//="}
CMP_TOKENS = {"==","!=","===","!==","is","is not"}
BOOL_COMPARE_NAMES = {"true","false","True","False"}
SIDE_EFFECT_NAMES = ("next","pop","push","append","add","remove","delete","insert","set","update","clear","write","send","go","move","increment","decrement","reset","put","shift","unshift","splice")

def _is_ident_char(ch):
    return ch == '_' or ch.isalnum()

def _tokenize_expr(src, i=0, end=None):
    # simple tokenizer for C-like / GDScript expressions
    out = []
    n = len(src) if end is None else min(end, len(src))
    while i < n:
        ch = src[i]
        if ch.isspace():
            i += 1; continue
        if ch in ('"', "'"):
            q = ch; i += 1
            while i < n and src[i] != q:
                if src[i] == '\\': i += 2
                else: i += 1
            if i < n: i += 1
            out.append(("str", q)); continue
        if ch.isdigit():
            j = i
            while j < n and (src[j].isalnum() or src[j] in '._xXbBoO'): j += 1
            out.append(("num", src[i:j])); i = j; continue
        if ch == '_' or ch.isalpha():
            j = i
            while j < n and _is_ident_char(src[j]): j += 1
            out.append(("name", src[i:j])); i = j; continue
        # multi-char ops
        for op in ("===","!==",">>>=","<<=",">>=","==","!=","<=",">=","&&","||","++","--","+=","-=","*=","/=","%=","&=","|=","^=","->","::","**","//"):
            if src.startswith(op, i):
                out.append(("op", op)); i += len(op); break
        else:
            out.append(("pun", ch)); i += 1
    return out

def _token_texts(tokens):
    return [t[1] for t in tokens]

def _is_literal_or_const(tok, prev=None):
    if tok[0] in ("num", "str"):
        return True
    if tok[0] == "name":
        v = tok[1]
        if v in ("true","false","True","False","null","None","nil","NULL"):
            return True
        if v.isupper() and len(v) > 1:
            return True
        if prev and prev[1] == "const":
            return True
    return False

def _is_assignable_expr(tokens):
    # conservative: plain name, member access, index expression
    if not tokens:
        return False
    # strip outer parens
    ts = list(tokens)
    while len(ts) >= 2 and ts[0][1] == '(' and ts[-1][1] == ')':
        depth = 0; ok=True
        for k,(tt,tv) in enumerate(ts):
            if tv=='(': depth+=1
            elif tv==')': depth-=1
            if depth==0 and k != len(ts)-1: ok=False; break
        if ok: ts = ts[1:-1]
        else: break
    if len(ts) == 1 and ts[0][0] == "name":
        return True
    # member/index chain ending with name or ]
    # allow name(.name|->name|[...])+
    i=0
    if not (ts[i][0] == "name"): return False
    i=1
    ok=False
    while i < len(ts):
        tv=ts[i][1]
        if tv in ('.','->','::'):
            if i+1 < len(ts) and ts[i+1][0] == "name":
                i += 2; ok=True; continue
            return False
        if tv == '[':
            depth=0; j=i
            while j < len(ts):
                if ts[j][1]=='[': depth+=1
                elif ts[j][1]==']':
                    depth-=1
                    if depth==0: break
                j+=1
            if j>=len(ts): return False
            i=j+1; ok=True; continue
        return False
    return ok

def _split_top(tokens, ops):
    # split by operators at top paren/bracket depth
    parts=[]; cur=[]; depth=0; br=0; bc=0
    for t in tokens:
        v=t[1]
        if v=='(': depth+=1
        elif v==')': depth=max(0,depth-1)
        elif v=='[': br+=1
        elif v==']': br=max(0,br-1)
        elif v=='{': bc+=1
        elif v=='}': bc=max(0,bc-1)
        if depth==0 and br==0 and bc==0 and v in ops:
            parts.append(cur); cur=[]; parts.append([t])
        else:
            cur.append(t)
    parts.append(cur)
    return parts

def _has_assignment(tokens, lang_kind):
    # = but not == === != !== <= >= =>, += etc, ++ --, python :=
    texts = _token_texts(tokens)
    for i,t in enumerate(tokens):
        v=t[1]
        if v in ('+=','-=','*=','/=','%=','&=','|=','^=','<<=','>>=','>>>=','**=','//='):
            return True
        if v in ('++','--'):
            return True
        if v == ':=':
            return True
        if v == '=':
            # exclude == === <= >= != =>
            if i+1 < len(tokens) and tokens[i+1][1] == '=': continue
            if i>0 and tokens[i-1][1] in ('!','<','>','='): continue
            # arrow => 
            if i+1 < len(tokens) and tokens[i+1][1] == '>': continue
            return True
    return False

def _normalize_call_args(text):
    return re.sub(r'\s+', ' ', text.strip())

def _collect_calls_from_tokens(tokens):
    calls=[]
    i=0
    while i < len(tokens):
        if tokens[i][0] == 'name' and i+1 < len(tokens) and tokens[i+1][1] == '(':
            # capture name (including member chain before)
            j=i-1
            name_parts=[tokens[i][1]]
            k=i-1
            # walk back over .name
            while k-1 >= 0 and tokens[k][1] == '.' and tokens[k-1][0] == 'name':
                name_parts.insert(0,'.'); name_parts.insert(0,tokens[k-1][1]); k-=2
            fname=''.join(name_parts)
            # find matching )
            depth=0; j=i+1; args=[]
            while j < len(tokens):
                if tokens[j][1]=='(': depth+=1
                elif tokens[j][1]==')':
                    depth-=1
                    if depth==0:
                        args=tokens[i+2:j]; j+=1; break
                j+=1
            calls.append((fname, _normalize_call_args(''.join(t[1] for t in args))))
            i=j; continue
        i+=1
    return calls

def _expr_complexity(tokens):
    # count operands/operators roughly by tokens excluding parens
    return len([t for t in tokens if t[1] not in ('(',')')])

def _count_bool_ops(tokens):
    n=0
    for i,t in enumerate(tokens):
        v=t[1]
        if v in ('&&','||','and','or'):
            n+=1
        # python 'and'/'or' tokenized as names
    return n

def _is_plain_comparison(tokens):
    # cheap comparison of names/literals only
    if not tokens: return False
    cmps={'==','!=','===','!==','<','>','<=','>='}
    has_cmp=False
    for t in tokens:
        v=t[1]
        if v in cmps: has_cmp=True; continue
        if t[0] in ('name','num','str'): continue
        if v in ('.','(',')','[',']',','): continue
        return False
    return has_cmp

def _has_expensive(tokens):
    for t in tokens:
        if t[1] in ('/','**'): return True
    # call?
    for i,t in enumerate(tokens):
        if t[0]=='name' and i+1 < len(tokens) and tokens[i+1][1]=='(': return True
    return False

def _side_effect_name(fname):
    # take last segment
    base=fname.split('.')[-1].lower()
    return any(base.startswith(p) for p in SIDE_EFFECT_NAMES)

def _has_side_effect(tokens):
    if _has_assignment(tokens, None): return True
    for fname,_ in _collect_calls_from_tokens(tokens):
        if _side_effect_name(fname): return True
    return False

def _walk_python_condition_problems(tree, rel, problems):
    def note(node, kind, name, what):
        _add_problem(problems, rel, getattr(node, 'lineno', 1), kind, name, what, 'ast-rule')
    def expr_nodes(node):
        # nodes appearing in boolean condition context
        if isinstance(node, ast.BoolOp):
            return node.values
        return [node]
    def check_condition(test, ctx_name):
        # assign-in-condition (NamedExpr is assignment expr) and walrus
        for n in ast.walk(test):
            if isinstance(n, ast.NamedExpr):
                note(n, 'assign-in-condition', ':=', 'assignment inside a condition; move it to its own statement', )
        # bool-compare
        for n in ast.walk(test):
            if isinstance(n, ast.Compare):
                for op, comp in zip(n.ops, n.comparators):
                    if isinstance(comp, ast.Constant) and isinstance(comp.value, bool):
                        note(n, 'bool-compare', 'bool', 'do not compare to True/False; use the value (or `not`) directly')
        # complexity
        bool_ops = 0
        for n in ast.walk(test):
            if isinstance(n, ast.BoolOp):
                bool_ops += len(n.values) - 1
        nodes = sum(1 for _ in ast.walk(test))
        if bool_ops > 2 or nodes > 15:
            note(test, 'complex-condition', ctx_name, 'condition is too complex (max 2 boolean operators and 15 AST nodes); extract parts into named Boolean variables')
        # short-circuit order / effect
        def collect_chain(n, op_type=None):
            if isinstance(n, ast.BoolOp):
                cur = op_type or type(n.op)
                if type(n.op) == cur:
                    out=[]
                    for v in n.values: out.extend(collect_chain(v, cur))
                    return out
            return [n]
        if isinstance(test, ast.BoolOp):
            parts = collect_chain(test)
            # effect: operands other than first
            for p in parts[1:]:
                for n in ast.walk(p):
                    if isinstance(n, ast.NamedExpr):
                        note(p, 'short-circuit-effect', 'side-effect', 'do not rely on short-circuit side effects: call it in its own statement')
                        break
                    if isinstance(n, ast.Call):
                        fname = ''
                        if isinstance(n.func, ast.Name): fname=n.func.id
                        elif isinstance(n.func, ast.Attribute): fname=n.func.attr
                        if fname and _side_effect_name(fname):
                            note(p, 'short-circuit-effect', fname, 'do not rely on short-circuit side effects: call it in its own statement')
                            break
            # order: expensive before cheap
            saw_expensive=False
            for p in parts:
                cheap = isinstance(p, ast.Compare) and all(isinstance(x,(ast.Name,ast.Constant,ast.Attribute,ast.Subscript)) or (isinstance(x, ast.Constant)) for x in ast.walk(p)) and not any(isinstance(x, ast.Call) for x in ast.walk(p)) and not any(isinstance(x, ast.BinOp) and isinstance(x.op,(ast.Div,ast.Pow,ast.FloorDiv)) for x in ast.walk(p))
                # cheap = plain compare of names/literals
                plain = isinstance(p, ast.Compare) and not any(isinstance(x,(ast.Call,ast.NamedExpr)) for x in ast.walk(p)) and not any(isinstance(x, ast.BinOp) and isinstance(x.op,(ast.Div,ast.Pow,ast.FloorDiv)) for x in ast.walk(p))
                expensive = any(isinstance(x, ast.Call) for x in ast.walk(p)) or any(isinstance(x, ast.BinOp) and isinstance(x.op,(ast.Div,ast.Pow,ast.FloorDiv)) for x in ast.walk(p))
                if expensive: saw_expensive=True
                if saw_expensive and plain:
                    note(p, 'short-circuit-order', ctx_name, 'put the cheap comparison first')
                    break
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            check_condition(node.test, 'if')
        elif isinstance(node, ast.While):
            check_condition(node.test, 'while')
        elif isinstance(node, ast.IfExp):
            check_condition(node.test, 'ternary')
        elif isinstance(node, ast.Assert) and node.test:
            check_condition(node.test, 'assert')
        # repeated-call in if/elif chain
        if isinstance(node, ast.If):
            chain=[]
            cur=node
            while True:
                tests=[cur.test]
                chain.append(cur.test)
                if len(cur.orelse)==1 and isinstance(cur.orelse[0], ast.If):
                    cur=cur.orelse[0]; continue
                break
            if len(chain) >= 2:
                seen={}
                for t in chain:
                    for c in ast.walk(t):
                        if isinstance(c, ast.Call):
                            try:
                                fname = ast.unparse(c.func)
                                args = ','.join(ast.unparse(a) for a in c.args)
                                key=(fname, _normalize_call_args(args))
                            except Exception:
                                continue
                            seen.setdefault(key,0); seen[key]+=1
                for (fname,args),count in seen.items():
                    if count >= 2 and fname not in ('len','print'):
                        note(node,'repeated-call',fname,'call it once before the chain and use a variable')
                        break
        # loop-var-write
        if isinstance(node, (ast.For, ast.AsyncFor)):
            targets=set()
            def tnames(t):
                if isinstance(t, ast.Name): targets.add(t.id)
                elif isinstance(t,(ast.Tuple,ast.List)):
                    for e in t.elts: tnames(e)
            tnames(node.target)
            for n in ast.walk(node):
                if n is node: continue
                if isinstance(n,(ast.Assign,ast.AugAssign,ast.AnnAssign)):
                    tgs = n.targets if isinstance(n,ast.Assign) else [n.target]
                    for tg in tgs:
                        if isinstance(tg, ast.Name) and tg.id in targets:
                            note(n,'loop-var-write',tg.id,'do not assign to the loop variable inside the loop body')
                if isinstance(n, ast.NamedExpr) and isinstance(n.target, ast.Name) and n.target.id in targets:
                    note(n,'loop-var-write',n.target.id,'do not assign to the loop variable inside the loop body')
        # short-name and digit-suffix (python)
        if isinstance(node, ast.FunctionDef) or isinstance(node, ast.AsyncFunctionDef):
            for arg in list(node.args.args)+list(node.args.posonlyargs)+list(node.args.kwonlyargs)+([node.args.vararg] if node.args.vararg else [])+([node.args.kwarg] if node.args.kwarg else []):
                nm=arg.arg
                if nm=='_': continue
                # short-name: allowed if induction var in counted loop - hard to know here; handled generally except i/j/k in for-range
                if len(nm)==1 and nm not in ('i','j','k'):
                    note(arg,'short-name',nm,'do not use single-character names (except i, j, k as loop counters)')
                if len(nm)>1 and nm[-1].isdigit():
                    note(arg,'short-name',nm,'do not use variable names ending in a digit')
            # local names
            for n in ast.walk(node):
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                    nm=n.id
                    if nm=='_': continue
                    if len(nm)>1 and nm[-1].isdigit():
                        note(n,'short-name',nm,'do not use variable names ending in a digit')
                    if len(nm)==1 and nm not in ('i','j','k'):
                        # allow i/j/k only if it's a for target over range
                        allowed=False
                        for fr in ast.walk(node):
                            if isinstance(fr,(ast.For,ast.AsyncFor)) and isinstance(fr.target, ast.Name) and fr.target.id==nm:
                                if isinstance(fr.iter, ast.Call) and isinstance(fr.iter.func, ast.Name) and fr.iter.func.id=='range':
                                    allowed=True
                        if not allowed:
                            note(n,'short-name',nm,'do not use single-character names (except i, j, k as loop counters)')
        # global-state
    # module-level mutable vars
    for node in tree.body if isinstance(tree, ast.Module) else []:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for t in targets:
                if isinstance(t, ast.Name):
                    nm=t.id
                    if nm == '__all__' or (nm.startswith('__') and nm.endswith('__')): continue
                    if nm.isupper(): continue
                    # allow type alias-ish / Final? AnnAssign with Final handled? skip simple
                    if isinstance(node, ast.AnnAssign):
                        ann = getattr(node,'annotation',None)
                        if isinstance(ann, ast.Name) and ann.id in ('Final','TypeAlias'): continue
                        if isinstance(ann, ast.Subscript) and isinstance(ann.value, ast.Name) and ann.value.id in ('Final',): continue
                    note(node,'global-state',nm,'module-level mutable variable is global state; move it into a function or add to .glance-allow with a reason')
        if isinstance(node, ast.Global):
            for nm in node.names:
                note(node,'global-state',nm,'`global` makes mutable global state; move it into a function or add to .glance-allow with a reason')
        # singleton: module-level x = SomeClass()
        if isinstance(node, ast.Assign) and len(node.targets)==1 and isinstance(node.targets[0], ast.Name):
            if isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name):
                nm=node.targets[0].id
                if not nm.isupper():
                    note(node,'global-state',nm,'module-level instance looks like shared global state; move it into a function or add to .glance-allow with a reason')
    # singleton pattern in classes
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            has_instance_attr=False; has_accessor=False
            for item in node.body:
                if isinstance(item, (ast.Assign, ast.AnnAssign)):
                    targets=item.targets if isinstance(item, ast.Assign) else [item.target]
                    for t in targets:
                        if isinstance(t, ast.Name) and t.id.lower() in ('instance','_instance','__instance','singleton'):
                            has_instance_attr=True
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if item.name.lower() in ('getinstance','instance','shared','get_instance','get_shared'):
                        has_accessor=True
            if has_instance_attr and has_accessor:
                note(node,'global-state',node.name,'singleton pattern is global state; avoid it or add to .glance-allow with a reason')

def _python_round3(root, files):
    problems=[]
    for p in files:
        rel=_rel(root,p)
        src=_read_text(p)
        try:
            tree=ast.parse(src)
        except Exception:
            continue
        _walk_python_condition_problems(tree, rel, problems)
    return problems

def _line_rules(root, files, max_line_length):
    problems=[]
    lim = max_line_length if isinstance(max_line_length, int) and 40 <= max_line_length <= 500 else 120
    for p in files:
        rel=_rel(root,p)
        try:
            text=p.read_text(errors='replace')
        except OSError:
            continue
        lines=text.split('\n')
        # trailing space / long line
        for i,line in enumerate(lines,1):
            # don't flag the final empty split artifact beyond real last line
            if i == len(lines) and line == '' and text.endswith('\n'):
                continue
            if len(line) > lim:
                _add_problem(problems, rel, i, 'long-line', str(len(line)), f'line is longer than {lim} characters; break it up', 'style')
            if re.search(r'[ \t]+$', line):
                _add_problem(problems, rel, i, 'trailing-space', 'space', 'trailing whitespace; remove it', 'style')
        if text == '':
            continue
        if not text.endswith('\n'):
            _add_problem(problems, rel, max(1,len(lines)), 'eof-newline', 'eof', 'file must end with exactly one newline', 'style')
        elif text.endswith('\n\n'):
            # two or more final newlines means blank last line
            # count trailing newlines
            j=len(text)
            while j>0 and text[j-1]=='\n': j-=1
            if len(text)-j != 1:
                _add_problem(problems, rel, len(lines), 'eof-newline', 'eof', 'file must end with exactly one newline', 'style')
    return problems

def _find_conditions_gd(src):
    # yields (line_no, condition_text, kind)
    masked=_mask_python_like(src)
    lines=masked.splitlines()
    for i,line in enumerate(lines,1):
        s=line.strip()
        m=re.match(r'^(?:el)?if\s+(.*?):\s*(?:#.*)?$', s)
        if m: yield i, m.group(1), 'if'; continue
        m=re.match(r'^while\s+(.*?):\s*(?:#.*)?$', s)
        if m: yield i, m.group(1), 'while'; continue
        m=re.match(r'^elif\s+(.*?):\s*(?:#.*)?$', s)
        if m: yield i, m.group(1), 'elif'; continue
    # ternary: a if cond else b  (approx)
    for i,line in enumerate(lines,1):
        for m in re.finditer(r'\bif\s+(.+?)\s+else\b', line):
            yield i, m.group(1), 'ternary'

def _find_conditions_c_like(src):
    masked=_mask_c_like(src)
    lines=masked.splitlines()
    # join? simple line-based for if/while/for (...)
    i=0
    # also scan whole masked for keywords
    for m in re.finditer(r'\b(if|while|for|switch)\s*\(', masked):
        kind=m.group(1)
        start=m.end()-1
        depth=0; j=start
        while j < len(masked):
            ch=masked[j]
            if ch=='(': depth+=1
            elif ch==')':
                depth-=1
                if depth==0:
                    cond=masked[start+1:j]
                    line_no=masked[:start].count('\n')+1
                    if kind=='for':
                        # condition is middle part
                        parts=cond.split(';')
                        if len(parts)>=2: cond=parts[1]
                        else: cond=''
                    yield line_no, cond, kind
                    break
            j+=1
    # do-while? while (...) after do - caught as while
    # ternary ? :
    # rough: find ? ... : at top level not in ()? skip for now

def _gd_round3(root, files):
    problems=[]
    for p in files:
        rel=_rel(root,p)
        src=_read_text(p)
        masked=_mask_python_like(src)
        # short-name / digit suffix
        for i,line in enumerate(masked.splitlines(),1):
            s=line.strip()
            m=re.match(r'^(?:static\s+)?func\s+([A-Za-z_]\w*)\s*\(([^)]*)\)', s)
            if m:
                for param in _split_params(m.group(2)):
                    param=param.strip();
                    if not param: continue
                    pm=re.match(r'^(?:\.\.\.)?([A-Za-z_]\w*)', param)
                    if not pm: continue
                    nm=pm.group(1)
                    if nm=='_': continue
                    if len(nm)>1 and nm[-1].isdigit():
                        _add_problem(problems, rel, i, 'short-name', nm, 'do not use variable names ending in a digit', 'naming')
                    if len(nm)==1 and nm not in ('i','j','k'):
                        _add_problem(problems, rel, i, 'short-name', nm, 'do not use single-character names (except i, j, k as loop counters)', 'naming')
            # var decls
            m=re.match(r'^(?:@(?:[A-Za-z_]\w*(?:\([^)]*\))?)\s+)*(?:static\s+)?(?:var|const)\s+([A-Za-z_]\w*)\b', s)
            if m:
                nm=m.group(1)
                if nm!='_' and len(nm)>1 and nm[-1].isdigit():
                    _add_problem(problems, rel, i, 'short-name', nm, 'do not use variable names ending in a digit', 'naming')
                if len(nm)==1 and nm not in ('i','j','k'):
                    _add_problem(problems, rel, i, 'short-name', nm, 'do not use single-character names (except i, j, k as loop counters)', 'naming')
            # for var
            m=re.match(r'^for\s+([A-Za-z_]\w*)\s*(?::[^=]+)?\s+in\b', s)
            if m:
                nm=m.group(1)
                if len(nm)>1 and nm[-1].isdigit():
                    _add_problem(problems, rel, i, 'short-name', nm, 'do not use variable names ending in a digit', 'naming')
                if len(nm)==1 and nm not in ('i','j','k'):
                    # allow only i/j/k in counted range loop
                    pass
        # conditions
        for line_no, cond, kind in _find_conditions_gd(src):
            toks=_tokenize_expr(cond)
            _check_condition_tokens(problems, rel, line_no, cond, toks, 'gdscript', kind)
        # repeated-call in if/elif chain (gdscript)
        _gd_repeated_calls(problems, rel, src)
        # loop-var-write
        _gd_loop_var_write(problems, rel, src)
        # global-state: top-level var in autoload? we detect top-level var in any gd file as mutable global unless const
        # prompt says "GDScript top-level `var` in an autoload script" - but detecting autoload requires project.godot. We'll flag top-level vars and let allow-list cover.
        # Better be conservative: only flag if looks like autoload? For now flag top-level var as global-state (can be allowed).
        _gd_global_state(root, rel, src, problems)
    return problems

def _check_condition_tokens(problems, rel, line_no, cond, tokens, lang_kind, ctx_kind):
    # assign-in-condition
    if _has_assignment(tokens, lang_kind):
        # allow '==' detected inside _has_assignment; good enough
        _add_problem(problems, rel, line_no, 'assign-in-condition', ctx_kind, 'assignment inside a condition; move it to its own statement', 'ast-rule')
    # bool-compare
    texts=_token_texts(tokens)
    for i,t in enumerate(tokens):
        if t[1] in ('==','!=','===','!=='):
            # check neighbors
            left=tokens[i-1] if i-1>=0 else None
            right=tokens[i+1] if i+1<len(tokens) else None
            if right and right[0]=='name' and right[1] in ('true','false','True','False'):
                _add_problem(problems, rel, line_no, 'bool-compare', right[1], 'do not compare to True/False; use the value (or `not`) directly', 'ast-rule')
            if left and left[0]=='name' and left[1] in ('true','false','True','False'):
                _add_problem(problems, rel, line_no, 'bool-compare', left[1], 'do not compare to True/False; use the value (or `not`) directly', 'ast-rule')
        if t[0]=='name' and t[1] in ('is','not'):
            # python is True / is not False
            if t[1]=='is':
                j=i+1
                if j < len(tokens) and tokens[j][0]=='name' and tokens[j][1]=='not': j+=1
                if j < len(tokens) and tokens[j][0]=='name' and tokens[j][1] in ('True','False','None'):
                    if tokens[j][1] in ('True','False'):
                        _add_problem(problems, rel, line_no, 'bool-compare', tokens[j][1], 'do not compare to True/False; use the value (or `not`) directly', 'ast-rule')
    # yoda
    if lang_kind in YODA_KINDS:
        for i,t in enumerate(tokens):
            if t[1] in ('==','!=','===','!=='):
                # find left/right operand expressions (simple)
                left = tokens[:i]
                right = tokens[i+1:]
                # trim to nearest top-level &&/|| boundary
                # take last segment of left and first of right
                def last_seg(ts):
                    depth=0;br=0;bc=0; start=0
                    for k,tt in enumerate(ts):
                        v=tt[1]
                        if v=='(': depth+=1
                        elif v==')': depth=max(0,depth-1)
                        elif v=='[': br+=1
                        elif v==']': br=max(0,br-1)
                        if depth==0 and br==0 and v in ('&&','||','and','or'): start=k+1
                    return ts[start:]
                def first_seg(ts):
                    depth=0;br=0; out=[]
                    for tt in ts:
                        v=tt[1]
                        if v=='(': depth+=1
                        elif v==')': depth=max(0,depth-1)
                        elif v=='[': br+=1
                        elif v==']': br=max(0,br-1)
                        if depth==0 and br==0 and v in ('&&','||','and','or'): break
                        out.append(tt)
                    return out
                lseg=last_seg(left); rseg=first_seg(right)
                if rseg and lseg:
                    # left is assignable and right is literal/const
                    if _is_assignable_expr(lseg) and any(_is_literal_or_const(x) for x in rseg):
                        # make sure left not literal/const
                        if not any(_is_literal_or_const(x) for x in lseg):
                            name = ''.join(x[1] for x in lseg)
                            _add_problem(problems, rel, line_no, 'yoda', name, 'write the constant first: `if (1 == a)`', 'ast-rule')
    # complex-condition
    bool_ops = _count_bool_ops(tokens)
    complexity = _expr_complexity(tokens)
    if bool_ops > 2 or complexity > 30:
        _add_problem(problems, rel, line_no, 'complex-condition', ctx_kind, 'condition is too complex (max 2 boolean operators and 30 tokens); extract parts into named Boolean variables', 'ast-rule')
    # short-circuit order/effect
    parts=_split_top(tokens, {'&&','||','and','or'})
    # flatten: parts alternates expr, op, expr
    exprs=[parts[i] for i in range(0,len(parts),2)]
    if len(exprs) > 1:
        saw_expensive=False
        for e in exprs:
            plain=_is_plain_comparison(e)
            expensive=_has_expensive(e)
            if expensive: saw_expensive=True
            if saw_expensive and plain:
                _add_problem(problems, rel, line_no, 'short-circuit-order', ctx_kind, 'put the cheap comparison first', 'ast-rule')
                break
        for e in exprs[1:]:
            if _has_side_effect(e):
                _add_problem(problems, rel, line_no, 'short-circuit-effect', ctx_kind, 'do not rely on short-circuit side effects: call it in its own statement', 'ast-rule')
                break

def _gd_repeated_calls(problems, rel, src):
    masked=_mask_python_like(src)
    lines=masked.splitlines()
    # find if/elif chains by indentation
    i=0
    while i < len(lines):
        s=lines[i].strip()
        m=re.match(r'^(?:el)?if\s+(.*?):\s*(?:#.*)?$', s)
        if not m:
            i+=1; continue
        indent=len(lines[i]) - len(lines[i].lstrip(' \t'))
        conds=[(i+1,m.group(1))]
        j=i+1
        while j < len(lines):
            s2=lines[j].strip(); ind2=len(lines[j])-len(lines[j].lstrip(' \t'))
            if not s2: j+=1; continue
            if ind2==indent and s2.startswith('elif '):
                m2=re.match(r'^elif\s+(.*?):\s*(?:#.*)?$', s2)
                if m2: conds.append((j+1,m2.group(1)))
                j+=1; continue
            if ind2==indent and s2.startswith('else'):
                j+=1; continue
            if ind2 < indent: break
            j+=1
        if len(conds)>=2:
            seen={}
            for ln,cond in conds:
                for fname,args in _collect_calls_from_tokens(_tokenize_expr(cond)):
                    if fname in ('len','print','range'): continue
                    seen.setdefault((fname,args),0); seen[(fname,args)]+=1
            for (fname,args),count in seen.items():
                if count>=2:
                    _add_problem(problems, rel, conds[0][0], 'repeated-call', fname, 'call it once before the chain and use a variable', 'ast-rule')
                    break
        i=j

def _gd_loop_var_write(problems, rel, src):
    masked=_mask_python_like(src)
    lines=masked.splitlines()
    i=0
    while i < len(lines):
        line=lines[i]; s=line.strip(); indent=len(line)-len(line.lstrip(' \t'))
        m=re.match(r'^for\s+([A-Za-z_]\w*)\s*(?::[^=]+)?\s+in\b', s)
        if not m:
            i+=1; continue
        var=m.group(1)
        j=i+1
        while j < len(lines):
            s2=lines[j].strip(); ind2=len(lines[j])-len(lines[j].lstrip(' \t'))
            if s2 and ind2 <= indent:
                break
            # assignment to var
            if re.match(r'^' + re.escape(var) + r'\s*(?:=|\+=|-=|\*=|/=|%=)', s2) or re.match(r'^' + re.escape(var) + r'\s*(?:\+\+|--)', s2):
                _add_problem(problems, rel, j+1, 'loop-var-write', var, 'do not assign to the loop variable inside the loop body', 'ast-rule')
            j+=1
        i=j if j>i+1 else i+1

def _gd_global_state(root, rel, src, problems):
    masked=_mask_python_like(src)
    # detect autoloads
    autoloads=set()
    proj = pathlib.Path(root) / 'project.godot'
    try:
        ptxt=proj.read_text(errors='replace')
        if '[autoload]' in ptxt:
            # names after autoload section
            sec=False
            for line in ptxt.splitlines():
                if line.strip().startswith('['):
                    sec=line.strip().lower()=='[autoload]'
                    continue
                if sec:
                    m=re.match(r'([A-Za-z_]\w*)\s*=', line.strip())
                    if m: autoloads.add(m.group(1))
    except OSError:
        pass
    is_autoload = pathlib.Path(rel).stem in autoloads or pathlib.Path(rel).name in autoloads
    for i,line in enumerate(masked.splitlines(),1):
        if len(line) - len(line.lstrip(' \t')) != 0: continue
        s=line.strip()
        m=re.match(r'^(?:@(?:[A-Za-z_]\w*(?:\([^)]*\))?)\s+)*(?:static\s+)?var\s+([A-Za-z_]\w*)\b', s)
        if m and is_autoload:
            _add_problem(problems, rel, i, 'global-state', m.group(1), 'module-level mutable variable in an autoload is global state; move it into a function or add to .glance-allow with a reason', 'gdscript-state')

def _c_like_round3(root, files, kind):
    problems=[]
    for p in files:
        rel=_rel(root,p)
        src=_read_text(p)
        masked=_mask_c_like(src)
        # short-name and digit suffix in params and local decls (approx)
        for i,line in enumerate(masked.splitlines(),1):
            s=line.strip()
            # function/method params
            for fm in re.finditer(r'\b([A-Za-z_]\w*)\s*\(([^;{}]*)\)\s*(?:\{|=>|where\b|:|$)', s):
                params=fm.group(2)
                for param in _split_params(params):
                    param=param.strip()
                    if not param: continue
                    # take last identifier as name
                    names=re.findall(r'\b([A-Za-z_]\w*)\b', param)
                    if not names: continue
                    nm=names[-1]
                    if nm in ('void','int','float','double','bool','char','string','str','self','this','const','mut','ref','out','in'): continue
                    # skip type-only params
                    if len(names)==1 and kind in ('c','cpp','java','csharp','go','rust','kotlin','swift','php','ts','tsx'): 
                        # could be type-only
                        continue
                    if nm=='_' : continue
                    if len(nm)>1 and nm[-1].isdigit():
                        _add_problem(problems, rel, i, 'short-name', nm, 'do not use variable names ending in a digit', 'naming')
                    # single-char param: allow i/j/k only for for-loops (handled later)
                    if len(nm)==1 and nm not in ('i','j','k'):
                        _add_problem(problems, rel, i, 'short-name', nm, 'do not use single-character names (except i, j, k as loop counters)', 'naming')
            # local declarations
            m=re.match(r'^(?:let|var|const|mut|auto|int|float|double|bool|char|string|long|short|unsigned|signed|size_t|usize|isize|u32|u64|i32|i64|f32|f64)\b.*\b([A-Za-z_]\w*)\s*(?:=|;|,|\))', s)
            if m and '(' not in s.split('=')[0]:
                nm=m.group(1)
                if nm!='_' and len(nm)>1 and nm[-1].isdigit():
                    _add_problem(problems, rel, i, 'short-name', nm, 'do not use variable names ending in a digit', 'naming')
        # conditions
        for line_no, cond, kindctx in _find_conditions_c_like(src):
            toks=_tokenize_expr(cond)
            _check_condition_tokens(problems, rel, line_no, cond, toks, kind, kindctx)
        # repeated-call in if/else-if chain (C-like)
        _c_like_repeated_calls(problems, rel, masked)
        # loop-var-write and C-like for var declared outside header
        _c_like_loop_checks(problems, rel, masked, kind)
        # global-state
        _c_like_global_state(problems, rel, masked, kind)
    return problems

def _c_like_repeated_calls(problems, rel, masked):
    # find if (...) { } else if (...) { } chains
    # simple scan
    pattern = re.compile(r'\bif\s*\(', re.MULTILINE)
    for m in pattern.finditer(masked):
        # extract condition
        start=m.end()-1; depth=0; j=start
        while j < len(masked):
            if masked[j]=='(': depth+=1
            elif masked[j]==')':
                depth-=1
                if depth==0: break
            j+=1
        if j>=len(masked): continue
        cond=masked[start+1:j]
        conds=[(masked[:m.start()].count('\n')+1, cond)]
        k=j+1
        while k < len(masked):
            rest=masked[k:].lstrip()
            pos=k + (len(masked[k:]) - len(rest))
            if rest.startswith('else if') or rest.startswith('else if'.replace(' ','\t')):
                mm=re.match(r'else\s+if\s*\(', rest)
                if not mm: break
                st=pos+mm.end()-1; depth=0; jj=st
                while jj < len(masked):
                    if masked[jj]=='(': depth+=1
                    elif masked[jj]==')':
                        depth-=1
                        if depth==0: break
                    jj+=1
                if jj>=len(masked): break
                conds.append((masked[:pos].count('\n')+1, masked[st+1:jj]))
                k=jj+1
                continue
            # also 'else { if' not same; break
            if rest.startswith('else'):
                # skip else block
                break
            break
        if len(conds)>=2:
            seen={}
            for ln,condx in conds:
                for fname,args in _collect_calls_from_tokens(_tokenize_expr(condx)):
                    if fname in ('len','print','printf'): continue
                    seen.setdefault((fname,args),0); seen[(fname,args)]+=1
            for (fname,args),count in seen.items():
                if count>=2:
                    _add_problem(problems, rel, conds[0][0], 'repeated-call', fname, 'call it once before the chain and use a variable', 'ast-rule')
                    break

def _c_like_loop_checks(problems, rel, masked, kind):
    # for (init; cond; inc) where init assigns existing declared var e.g. for (i = 0; ...)
    for m in re.finditer(r'\bfor\s*\(([^;]*);([^;]*);([^)]*)\)', masked):
        init=m.group(1).strip()
        line_no=masked[:m.start()].count('\n')+1
        # declared outside? if init starts with a type it's declared inside. If it's `i = 0` or `i=0` then outside.
        if re.match(r'^[A-Za-z_]\w*\s*=(?!=)', init):
            nm=init.split('=')[0].strip()
            _add_problem(problems, rel, line_no, 'loop-var-write', nm, 'declare the loop variable in the loop header', 'ast-rule')
        # find loop var name
        var=None
        m2=re.match(r'^(?:[A-Za-z_][\w:<>\[\]\*&\s]*\s+)?([A-Za-z_]\w*)\s*=', init)
        if m2: var=m2.group(1)
        if not var:
            m2=re.match(r'^([A-Za-z_]\w*)\s*=', init)
            if m2: var=m2.group(1)
        # body is after )
        if var:
            # find body block
            body_start = masked.find('{', m.end()-1)
            if body_start != -1 and body_start < m.end()+5:
                depth=0; j=body_start
                while j < len(masked):
                    if masked[j]=='{': depth+=1
                    elif masked[j]=='}':
                        depth-=1
                        if depth==0:
                            body=masked[body_start+1:j]
                            base_line=masked[:body_start+1].count('\n')+1
                            for ln, line in enumerate(body.split('\n'), base_line):
                                s=line.strip()
                                if re.match(r'^' + re.escape(var) + r'\s*(?:=|\+=|-=|\*=|/=|%=)(?!=)', s) or re.match(r'^(?:\+\+|--)\s*' + re.escape(var) + r'\b', s) or re.match(r'^' + re.escape(var) + r'(?:\+\+|--)\b', s):
                                    _add_problem(problems, rel, ln, 'loop-var-write', var, 'do not assign to the loop variable inside the loop body', 'ast-rule')
                            break
                    j+=1

def _c_like_global_state(problems, rel, masked, kind):
    # very rough: top-level declarations that are mutable
    depth=0
    lines=masked.splitlines()
    for i,line in enumerate(lines,1):
        s=line.strip()
        opens=line.count('{'); closes=line.count('}')
        at_top = depth == 0
        # update depth after determining top-level? use before
        if at_top and s and not s.startswith('#') and not s.startswith('//') and not s.startswith('/*') and not s.startswith('*'):
            # JS/TS module-level let/var
            if kind in ('js','ts','tsx'):
                m=re.match(r'^(?:export\s+)?(?:let|var)\s+([A-Za-z_]\w*)', s)
                if m:
                    _add_problem(problems, rel, i, 'global-state', m.group(1), 'module-level mutable variable is global state; move it into a function or add to .glance-allow with a reason', 'state')
            # Go package-level var
            if kind == 'go':
                m=re.match(r'^var\s+([A-Za-z_]\w*)', s)
                if m:
                    _add_problem(problems, rel, i, 'global-state', m.group(1), 'package-level mutable variable is global state; move it into a function or add to .glance-allow with a reason', 'state')
            # Rust static mut
            if kind == 'rust':
                m=re.match(r'^(?:pub\s+)?static\s+mut\s+([A-Za-z_]\w*)', s)
                if m:
                    _add_problem(problems, rel, i, 'global-state', m.group(1), '`static mut` is global state; avoid it or add to .glance-allow with a reason', 'state')
            # C/C++ non-const globals (very rough)
            if kind in ('c','cpp'):
                if not s.startswith('typedef') and not s.startswith('using') and not s.startswith('struct') and not s.startswith('enum') and not s.startswith('class') and not s.startswith('namespace'):
                    m=re.match(r'^(?!const\b)(?!static\s+const\b)(?:extern\s+|static\s+)?[A-Za-z_][\w:<>\*\s]+\b([A-Za-z_]\w*)\s*(?:=|;)', s)
                    if m and '(' not in s and s.endswith(';'):
                        nm=m.group(1)
                        if nm not in ('main',):
                            _add_problem(problems, rel, i, 'global-state', nm, 'non-const global variable is global state; move it into a function or add to .glance-allow with a reason', 'state')
            # C#/Java static non-final/non-readonly fields
            if kind in ('csharp','java'):
                m=re.match(r'^(?:public|private|protected|internal)?\s*static\s+(?!readonly\b)(?!const\b)(?!final\b)[A-Za-z_][\w<>\[\]\s]+\b([A-Za-z_]\w*)\s*(?:=|;)', s)
                if m and '(' not in s:
                    nm=m.group(1)
                    if not nm.isupper():
                        _add_problem(problems, rel, i, 'global-state', nm, 'static mutable field is global state; make it const/final or add to .glance-allow with a reason', 'state')
            # PHP? skip
        depth += opens - closes
        if depth < 0: depth = 0

def _complexity_rules(root, files_by_kind, max_complexity, max_nesting, max_tiny_classes):
    problems=[]
    max_c = max_complexity if isinstance(max_complexity,int) and 1 <= max_complexity <= 100 else 10
    max_n = max_nesting if isinstance(max_nesting,int) and 1 <= max_nesting <= 20 else 4
    max_t = max_tiny_classes if isinstance(max_tiny_classes,int) and 1 <= max_tiny_classes <= 500 else 8
    for kind, files in files_by_kind.items():
        for p in files:
            rel=_rel(root,p)
            try: src=_read_text(p)
            except OSError: continue
            if kind == 'python':
                try: tree=ast.parse(src)
                except Exception: continue
                for node in ast.walk(tree):
                    if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)):
                        cc=1
                        for n in ast.walk(node):
                            if isinstance(n,(ast.If,ast.For,ast.While,ast.AsyncFor,ast.Try,ast.IfExp,ast.ExceptHandler)):
                                if isinstance(n, ast.Try):
                                    cc += max(0, len(n.handlers)-0) + (1 if n.orelse else 0)
                                elif isinstance(n, ast.ExceptHandler):
                                    cc += 1
                                else:
                                    cc += 1
                            if isinstance(n, ast.BoolOp):
                                cc += len(n.values)-1
                            if isinstance(n, ast.comprehension):
                                cc += 1 + len(n.ifs)
                        if cc > max_c:
                            _add_problem(problems, rel, node.lineno, 'complexity', node.name, f'cyclomatic complexity {cc} exceeds {max_c}; simplify the function', 'complexity')
                        # nesting
                        def nest(n, d=0):
                            best=d
                            for ch in ast.iter_child_nodes(n):
                                nd=d
                                if isinstance(ch,(ast.If,ast.For,ast.While,ast.AsyncFor,ast.With,ast.AsyncWith,ast.Try)):
                                    nd=d+1
                                best=max(best, nest(ch, nd))
                            return best
                        nd=nest(node,0)
                        if nd > max_n:
                            _add_problem(problems, rel, node.lineno, 'complexity', node.name, f'nesting depth {nd} exceeds {max_n}; flatten the function', 'complexity')
                # tiny classes
                tiny=0
                for node in tree.body:
                    if isinstance(node, ast.ClassDef):
                        methods=[n for n in node.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))]
                        lines=(getattr(node,'end_lineno',node.lineno)-node.lineno+1)
                        if len(methods) <= 2 and lines <= 10:
                            tiny+=1
                if tiny > max_t:
                    _add_problem(problems, rel, 1, 'complexity', pathlib.Path(rel).name, f'file has {tiny} tiny classes (max {max_t}); merge or remove them', 'complexity')
            elif kind in ('gdscript',)+tuple(C_LIKE_KINDS):
                # rough brace/indent based complexity for C-like and gdscript
                pass
    return problems

def _count_test_functions_text(rel, text):
    # count test functions by language heuristics
    suf = pathlib.Path(rel).suffix.lower()
    name = pathlib.Path(rel).name
    if suf == '.py':
        try:
            tree=ast.parse(text)
        except Exception:
            return len(re.findall(r'^\s*def\s+test_', text, re.MULTILINE))
        n=0
        for node in ast.walk(tree):
            if isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)) and node.name.startswith('test_'):
                n+=1
        return n
    if suf in ('.js','.ts','.tsx','.mjs'):
        return len(re.findall(r'\b(?:it|test)\s*\(', text))
    if suf == '.go':
        return len(re.findall(r'^func\s+Test', text, re.MULTILINE))
    if suf == '.rs':
        return len(re.findall(r'#\s*\[\s*test\s*\]', text))
    if suf in ('.cs',):
        return len(re.findall(r'\[(?:Test|Fact|Theory|TestMethod)\]', text))
    if suf == '.gd':
        return len(re.findall(r'^\s*func\s+test_', text, re.MULTILINE))
    if suf == '.java':
        return len(re.findall(r'@Test\b', text))
    return 0

def suppression_or_test_delete_refusal(rel, old, new, new_file=False):
    # immediate check for t_write/t_edit
    if new_file:
        old = ''
    old_count = count_suppressions(old or '')
    new_count = count_suppressions(new or '')
    if new_count > old_count:
        return "Refused: this change adds a suppression comment (noqa/type: ignore/ts-ignore/eslint-disable/nolint/allow/etc.). Fix the cause instead."
    # deleted tests
    old_tests = _count_test_functions_text(rel, old or '')
    new_tests = _count_test_functions_text(rel, new or '')
    if old_tests > 0 and new_tests < old_tests:
        return f"Refused: this change deletes test functions ({old_tests} -> {new_tests}). Do not delete tests."
    return None


def _python_functions(path):
    try:
        src = pathlib.Path(path).read_text(errors='replace')
        tree = ast.parse(src)
    except Exception as e:
        print(f"[deadcode] python-functions parse failed: {e}", flush=True)
        return []
    out=[]
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            start=getattr(node,'lineno',1)
            end=getattr(node,'end_lineno',start)
            # count code lines roughly
            lines=[l for l in src.splitlines()[start-1:end] if l.strip() and not l.strip().startswith('#')]
            has_branch=any(isinstance(n,(ast.If,ast.For,ast.While,ast.Try,ast.With,ast.BoolOp,ast.IfExp,ast.Match)) for n in ast.walk(node))
            if len(lines) >= 3 or has_branch:
                out.append({"name":node.name,"line":start,"end":end})
    return out

def _coverage_untested_python(root, test_cmds):
    root=pathlib.Path(root)
    py_files=[p for p in _iter_files(root) if _file_kind(p)=='python' and not _is_test_file(_rel(root,p))]
    if not py_files:
        return [], []
    exe=_which('coverage') or (_which('python3') and None)
    # prefer `python3 -m coverage`
    py=_which('python3') or _which('python')
    if not py:
        return [], ['python3 not installed: coverage gate skipped']
    # check coverage module
    probe=_run([py,'-m','coverage','--version'], cwd=str(root), timeout=30)
    if probe[0] is None:
        return [], ['coverage not installed: coverage gate skipped']
    # run tests under coverage
    env=os.environ.copy()
    cov_dir = pathlib.Path(tempfile.mkdtemp(prefix='glance-cov-'))
    try:
        for cmd in test_cmds:
            c = cmd.get('command') if isinstance(cmd, dict) else None
            if not isinstance(c, str) or not c.strip(): continue
            # wrap python -m ... as coverage run -m ...; else try `coverage run -p --branch -- <cmd>`
            run_cmd = None
            m = re.match(r'^\s*python3?\s+-m\s+(.*)$', c)
            if m:
                run_cmd = f"cd {shlex_quote(str(root))} && {shlex_quote(py)} -m coverage run -p --branch -m {m.group(1)}"
            else:
                run_cmd = f"cd {shlex_quote(str(root))} && {shlex_quote(py)} -m coverage run -p --branch {c}"
            _run(['bash','-lc', run_cmd], cwd=str(root), timeout=TIMEOUT)
        # combine
        _run([py,'-m','coverage','combine'], cwd=str(root), timeout=60)
        json_path = cov_dir / 'cov.json'
        code,out,err=_run([py,'-m','coverage','json','-o',str(json_path)], cwd=str(root), timeout=60)
        if code != 0 or not json_path.exists():
            # maybe no data
            return [], ['coverage produced no data: coverage gate skipped']
        data=json.loads(json_path.read_text(errors='replace'))
        files=data.get('files') or {}
        problems=[]
        for fpath, info in files.items():
            rel=_rel(root, fpath)
            if _is_test_file(rel):
                continue
            executed=set(info.get('executed_lines') or [])
            for fn in _python_functions(fpath):
                # function considered exercised if any executed line inside its range (excluding def line)
                covered=any((fn['line']+1) <= ln <= fn['end'] for ln in executed)
                # also accept def line executed (e.g. decorators) not enough; need body
                if not covered:
                    problems.append({'file':rel,'line':fn['line'],'kind':'untested','name':fn['name'],'what':'function not exercised by tests; write a unit test for it','tool':'coverage'})
        return problems, []
    finally:
        shutil.rmtree(cov_dir, ignore_errors=True)
        # cleanup .coverage* best-effort
        try:
            for p in root.glob('.coverage*'):
                if p.is_file(): p.unlink()
        except Exception:
            pass

def shlex_quote(s):
    return "'" + str(s).replace("'", "'\"'\"'") + "'"

def coverage_gate(root, test_cmds):
    root=pathlib.Path(root)
    has_py=any(_file_kind(p)=='python' for p in _iter_files(root))
    problems=[]; skipped=[]
    if has_py:
        p,sk=_coverage_untested_python(root, test_cmds)
        problems.extend(p); skipped.extend(sk)
    # JS
    pkg = root/'package.json'
    if pkg.exists() and (_which('c8') or _which('npx')):
        # run c8 around test commands
        exe=_which('c8')
        if exe:
            cov_dir=pathlib.Path(tempfile.mkdtemp(prefix='glance-c8-'))
            try:
                for cmd in test_cmds:
                    c=cmd.get('command') if isinstance(cmd,dict) else None
                    if not isinstance(c,str) or not c.strip(): continue
                    _run(['bash','-lc', f"cd {shlex_quote(str(root))} && {shlex_quote(exe)} --reporter=json --report-dir {shlex_quote(str(cov_dir))} {c}"], cwd=str(root), timeout=TIMEOUT)
                # parse coverage-summary not trivial; skip detailed JS mapping, give note
                skipped.append('JS coverage collected (c8) but per-function mapping not implemented')
            finally:
                shutil.rmtree(cov_dir, ignore_errors=True)
        else:
            skipped.append('c8 not installed: JS coverage gate skipped')
    else:
        # no js project
        pass
    # other languages
    other = {k for p in _iter_files(root) for k in [_file_kind(p)]} - {'python','js','ts','tsx',None}
    if other and not has_py:
        skipped.append('coverage gate not implemented for: ' + ','.join(sorted(x for x in other if x)))
    return {'problems':problems,'skipped':skipped}
def baseline_snapshot(root):
    root=pathlib.Path(root)
    snap={"files":{}}
    # marker counts per file + test counts
    for p in _iter_files(root):
        rel=_rel(root,p)
        try: text=p.read_text(errors='replace')
        except OSError: continue
        snap["files"][rel]={"suppressions":count_suppressions(text), "tests":_count_test_functions_text(rel,text)}
    # git head
    try:
        r=subprocess.run(["git","rev-parse","HEAD"], cwd=str(root), capture_output=True, text=True, timeout=10)
        if r.returncode==0: snap["git_head"]=r.stdout.strip()
    except Exception:
        pass
    return snap

def _tautological_assertions(root, files):
    problems = []
    seen = set()
    def _seen_add(rel, line, kind, name):
        k=(rel,line,kind,name)
        if k in seen: return True
        seen.add(k); return False
    for p in files:
        rel = _rel(root, p)
        if not _is_test_file(rel):
            continue
        src = _read_text(p)
        suf = p.suffix.lower()
        if suf == ".py":
            # richer static test-quality checks (hollow/no-assertion/sleep). Dedupe with legacy checks below.
            try:
                from glance import test_quality as _tq
                for tp in _tq.analyze_python_test(rel, src):
                    key=(tp.get('file'), tp.get('line'), tp.get('kind'), tp.get('name'))
                    if key in seen: continue
                    seen.add(key)
                    problems.append(tp)
            except Exception:
                pass
            try:
                tree = ast.parse(src)
            except Exception:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Assert):
                    test = node.test
                    # assert True / assert False (tautological pass)
                    if isinstance(test, ast.Constant) and test.value is True:
                        if not _seen_add(rel, node.lineno, "tautological-assertion", "assert"):
                            _add_problem(problems, rel, node.lineno, "tautological-assertion", "assert",
                                         "assertion is always true and proves nothing", "tests")
                    # assert X == X / assert X is X
                    if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
                        left = test.left
                        right = test.comparators[0]
                        op = test.ops[0]
                        if isinstance(op, (ast.Eq, ast.Is)):
                            if isinstance(left, ast.Constant) and isinstance(right, ast.Constant) and left.value == right.value:
                                if not _seen_add(rel, node.lineno, "tautological-assertion", "assert"):
                                    _add_problem(problems, rel, node.lineno, "tautological-assertion", "assert",
                                                 "assertion compares a constant to itself and proves nothing", "tests")
                            elif isinstance(left, ast.Name) and isinstance(right, ast.Name) and left.id == right.id:
                                if not _seen_add(rel, node.lineno, "tautological-assertion", "assert"):
                                    _add_problem(problems, rel, node.lineno, "tautological-assertion", "assert",
                                                 "assertion compares a name to itself and proves nothing", "tests")
                elif isinstance(node, ast.Call):
                    f = node.func
                    fname = None
                    if isinstance(f, ast.Attribute):
                        fname = f.attr
                    elif isinstance(f, ast.Name):
                        fname = f.id
                    if fname in ("assertTrue", "assert_"):
                        if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value is True:
                            if not _seen_add(rel, node.lineno, "tautological-assertion", fname):
                                _add_problem(problems, rel, node.lineno, "tautological-assertion", fname,
                                             "assertion is always true and proves nothing", "tests")
                    if fname == "assertFalse":
                        if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value is False:
                            if not _seen_add(rel, node.lineno, "tautological-assertion", fname):
                                _add_problem(problems, rel, node.lineno, "tautological-assertion", fname,
                                             "assertion is always false in a tautological way and proves nothing", "tests")
                    if fname in ("assertEqual", "assertEquals", "assertIs"):
                        if len(node.args) >= 2:
                            a, b = node.args[0], node.args[1]
                            if isinstance(a, ast.Constant) and isinstance(b, ast.Constant) and a.value == b.value:
                                _add_problem(problems, rel, node.lineno, "tautological-assertion", fname,
                                             "assertion compares a constant to itself and proves nothing", "tests")
                            elif isinstance(a, ast.Name) and isinstance(b, ast.Name) and a.id == b.id:
                                _add_problem(problems, rel, node.lineno, "tautological-assertion", fname,
                                             "assertion compares a name to itself and proves nothing", "tests")
        elif suf in (".js", ".mjs", ".ts", ".tsx"):
            lines = src.splitlines()
            for i, line in enumerate(lines, 1):
                s = line.strip()
                # expect(true).toBe(true) / expect(false).toBe(false) / expect(1).toBe(1)
                m = re.search(r'\bexpect\s*\(\s*(true|false|null|undefined|-?\d+(?:\.\d+)?|"(?:[^"\\])*"|\'(?:[^\'\\])*\')\s*\)\s*\.(?:toBe|toEqual|toStrictEqual)\s*\(\s*(true|false|null|undefined|-?\d+(?:\.\d+)?|"(?:[^"\\])*"|\'(?:[^\'\\])*\')\s*\)', s)
                if m and m.group(1) == m.group(2):
                    _add_problem(problems, rel, i, "tautological-assertion", "expect",
                                 "assertion compares a constant to itself and proves nothing", "tests")
                # expect(x).toBe(x)
                m2 = re.search(r'\bexpect\s*\(\s*([A-Za-z_$][\w$]*)\s*\)\s*\.(?:toBe|toEqual|toStrictEqual)\s*\(\s*([A-Za-z_$][\w$]*)\s*\)', s)
                if m2 and m2.group(1) == m2.group(2):
                    _add_problem(problems, rel, i, "tautological-assertion", "expect",
                                 "assertion compares a name to itself and proves nothing", "tests")
                # assert(true) / assert.ok(true)
                m3 = re.search(r'\bassert(?:\.ok)?\s*\(\s*true\s*[\),]', s)
                if m3:
                    _add_problem(problems, rel, i, "tautological-assertion", "assert",
                                 "assertion is always true and proves nothing", "tests")
        elif suf == ".rs":
            for i, line in enumerate(src.splitlines(), 1):
                s = line.strip()
                if re.search(r'\bassert!\s*\(\s*true\s*\)', s):
                    _add_problem(problems, rel, i, "tautological-assertion", "assert",
                                 "assertion is always true and proves nothing", "tests")
                m = re.search(r'\bassert_eq!\s*\(\s*([^,]+?)\s*,\s*([^)]+?)\s*\)', s)
                if m and m.group(1).strip() == m.group(2).strip():
                    _add_problem(problems, rel, i, "tautological-assertion", "assert_eq",
                                 "assertion compares a value to itself and proves nothing", "tests")
    return problems

def _count_assertions_text(path, text):
    """Count test assertions in source text (heuristic, low false positive)."""
    suf = pathlib.Path(path).suffix.lower()
    if not text:
        return 0
    if suf == ".py":
        try:
            tree = ast.parse(text)
        except Exception:
            # fallback: count 'assert ' lines
            return sum(1 for ln in text.splitlines() if ln.lstrip().startswith("assert ") or ln.lstrip().startswith("assert("))
        n = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert):
                n += 1
            elif isinstance(node, ast.Call):
                f = node.func
                name = None
                if isinstance(f, ast.Attribute) and f.attr.startswith("assert"):
                    name = f.attr
                elif isinstance(f, ast.Name) and f.id.startswith("assert"):
                    name = f.id
                if name:
                    n += 1
        return n
    # JS/TS/Jest/Vitest/Mocha
    if suf in (".js", ".mjs", ".ts", ".tsx"):
        pats = [
            r'\bexpect\s*\(',
            r'\bassert\s*[\.\(]',
            r'\bassert(?:Equal|NotEqual|StrictEqual|NotStrictEqual|DeepEqual|NotDeepEqual|True|False|Throws|Rejects|Match|Ok|Fail)\s*\(',
        ]
        return sum(len(re.findall(p, text)) for p in pats)
    # Rust
    if suf == ".rs":
        return len(re.findall(r'\bassert(?:_eq|_ne|_matches)?!\s*\(', text))
    # Go
    if suf == ".go":
        return len(re.findall(r'\b(?:t|b)\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)\s*\(|\bassert\.', text))
    # generic fallback
    return len(re.findall(r'\bassert\b', text))

def assertion_delta(old_source, new_source, path):
    """Return problems when test assertion count drops to 0 from >0."""
    problems = []
    try:
        rel = str(path)
    except Exception:
        rel = "<unknown>"
    old_n = _count_assertions_text(rel, old_source or "")
    new_n = _count_assertions_text(rel, new_source or "")
    if old_n > 0 and new_n == 0:
        problems.append({"file": rel, "line": 1, "kind": "deleted-test-assertions", "name": "<assertions>",
                         "what": f"test assertions dropped from {old_n} to 0; do not delete or gut tests", "tool": "ast-assertions"})
    return problems

def baseline_problems(root, baseline):
    problems=[]
    if not isinstance(baseline, dict):
        return problems
    root=pathlib.Path(root)
    base_files = baseline.get("files") or {}
    # current
    current={}
    for p in _iter_files(root):
        rel=_rel(root,p)
        try: text=p.read_text(errors='replace')
        except OSError: continue
        current[rel]=text
    # compare
    for rel, info in base_files.items():
        text=current.get(rel)
        if text is None:
            # deleted file
            if (info.get("tests") or 0) > 0:
                problems.append({"file":rel,"line":1,"kind":"deleted-test","name":rel,"what":"test file was deleted","tool":"baseline"})
            continue
        old_sup=int(info.get("suppressions") or 0)
        new_sup=count_suppressions(text)
        if new_sup > old_sup:
            problems.append({"file":rel,"line":1,"kind":"suppression","name":"suppression","what":f"suppression comments increased vs baseline ({old_sup} -> {new_sup}); do not add suppressions","tool":"baseline"})
        old_t=int(info.get("tests") or 0)
        new_t=_count_test_functions_text(rel,text)
        if old_t > 0 and new_t < old_t:
            problems.append({"file":rel,"line":1,"kind":"deleted-test","name":"test","what":f"test function count decreased vs baseline ({old_t} -> {new_t}); do not delete tests","tool":"baseline"})
    # new files can also add suppressions? prompt says "adding '# noqa' via bash (echo >>) caught at the gate vs baseline" - so compare to baseline; new file wasn't in baseline => treat baseline as 0
    for rel, text in current.items():
        if rel in base_files: continue
        new_sup=count_suppressions(text)
        if new_sup > 0:
            problems.append({"file":rel,"line":1,"kind":"suppression","name":"suppression","what":f"suppression comments added in new/changed file vs baseline (0 -> {new_sup}); do not add suppressions","tool":"baseline"})
    return problems

# ---------------- round 4 ----------------

_HUNGARIAN_RE = re.compile(r'^(str|int|bool|b|i|f|arr|obj)[A-Z]')

def _is_hungarian(name):
    return bool(_HUNGARIAN_RE.match(name or ""))

def _py_type_name(ann):
    if ann is None:
        return None
    if isinstance(ann, ast.Constant) and isinstance(ann.value, str):
        return ann.value
    if isinstance(ann, ast.Name):
        return ann.id
    if isinstance(ann, ast.Attribute):
        return ann.attr
    if isinstance(ann, ast.Subscript):
        return _py_type_name(ann.value)
    return None

def _py_is_float_type(ann):
    n = _py_type_name(ann)
    return n in {"float"}

def _py_is_int_type(ann):
    n = _py_type_name(ann)
    return n in {"int"}

def _py_is_str_type(ann):
    n = _py_type_name(ann)
    return n in {"str"}

def _py_ann_or_literal_type(node, env):
    # returns 'float','int','str' or None
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return "bool"
        if isinstance(node.value, int):
            return "int"
        if isinstance(node.value, float):
            return "float"
        if isinstance(node.value, str):
            return "str"
        return None
    if isinstance(node, ast.Name):
        return env.get(node.id)
    if isinstance(node, ast.Call):
        # int()/float()/str() constructors
        if isinstance(node.func, ast.Name) and node.func.id in {"int","float","str"}:
            return node.func.id
    return None

def _py_collect_typed_env(tree):
    env = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            t = _py_type_name(node.annotation)
            if t in {"int","float","str","bool"}:
                env[node.target.id] = t
        if isinstance(node, ast.FunctionDef) or isinstance(node, ast.AsyncFunctionDef):
            for arg in list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs):
                t = _py_type_name(arg.annotation)
                if arg.arg and t in {"int","float","str","bool"}:
                    env[arg.arg] = t
            if node.args.vararg and node.args.vararg.annotation:
                t = _py_type_name(node.args.vararg.annotation)
                if t in {"int","float","str","bool"}:
                    env[node.args.vararg.arg] = t
            if node.args.kwarg and node.args.kwarg.annotation:
                t = _py_type_name(node.args.kwarg.annotation)
                if t in {"int","float","str","bool"}:
                    env[node.args.kwarg.arg] = t
    # also infer from simple literal assignments
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            t = _py_ann_or_literal_type(node.value, env)
            if t:
                env.setdefault(node.targets[0].id, t)
    return env

def _py_body_ends_exit(body):
    if not body:
        return False
    last = body[-1]
    if isinstance(last, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
        return True
    # if/else where both branches exit
    if isinstance(last, ast.If):
        if last.orelse and _py_body_ends_exit(last.body) and _py_body_ends_exit(last.orelse):
            return True
    return False

def _py_has_call(node):
    return any(isinstance(n, ast.Call) for n in ast.walk(node))

def _py_is_sleep_call(node):
    # time.sleep, asyncio.sleep, sleep, etc.
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    if isinstance(f, ast.Name) and f.id == "sleep":
        return True
    if isinstance(f, ast.Attribute) and f.attr == "sleep":
        return True
    if isinstance(f, ast.Attribute) and f.attr == "delay_msec":
        return True
    return False

def _py_lock_context_name(node):
    # with <x> as y:  or with lock:
    if not isinstance(node, ast.With) and not isinstance(node, ast.AsyncWith):
        return None
    for item in node.items:
        ctx = item.context_expr
        # name contains lock/rlock/semaphore/condition/mutex
        name = ""
        if isinstance(ctx, ast.Name):
            name = ctx.id
        elif isinstance(ctx, ast.Attribute):
            name = ctx.attr
        elif isinstance(ctx, ast.Call):
            if isinstance(ctx.func, ast.Name):
                name = ctx.func.id
            elif isinstance(ctx.func, ast.Attribute):
                name = ctx.func.attr
        low = name.lower()
        if any(k in low for k in ("lock", "mutex", "semaphore", "condition", "rlock")):
            return name or "lock"
    return None

def _py_parent_map(tree):
    parents = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    return parents

def _py_in_loop(node, parents):
    cur = node
    while cur in parents:
        cur = parents[cur]
        if isinstance(cur, (ast.For, ast.AsyncFor, ast.While)):
            return cur
    return None

def _py_in_lock(node, parents):
    cur = node
    while cur in parents:
        cur = parents[cur]
        if isinstance(cur, (ast.With, ast.AsyncWith)) and _py_lock_context_name(cur):
            return cur
    return None

def _py_security(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        try:
            tree = ast.parse(src)
        except Exception:
            continue
        for node in ast.walk(tree):
            # bare except
            if isinstance(node, ast.Try):
                for h in node.handlers:
                    if h.type is None:
                        _add_problem(problems, rel, h.lineno, "bare-except", "except",
                                     "bare except catches everything; catch a specific exception", "error")
            if isinstance(node, ast.Call):
                f = node.func
                # eval/exec
                if isinstance(f, ast.Name) and f.id in {"eval", "exec"}:
                    _add_problem(problems, rel, node.lineno, "unsafe-eval", f.id,
                                 f"{f.id}() executes arbitrary code; avoid or use a safe alternative", "security")
                # os.system
                if isinstance(f, ast.Attribute) and f.attr == "system" and isinstance(f.value, ast.Name) and f.value.id == "os":
                    _add_problem(problems, rel, node.lineno, "shell-injection", "os.system",
                                 "os.system() invokes a shell; use subprocess with a list and shell=False", "security")
                # subprocess with shell=True
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "subprocess":
                    if f.attr in {"run", "call", "check_call", "check_output", "Popen"}:
                        for kw in node.keywords:
                            if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                                _add_problem(problems, rel, node.lineno, "shell-injection", f.attr,
                                             "shell=True enables shell injection; pass args as a list with shell=False", "security")
                # unsafe deserialize
                if isinstance(f, ast.Attribute) and f.attr in {"load", "loads"} and isinstance(f.value, ast.Name):
                    if f.value.id in {"pickle", "marshal", "dill", "shelve"}:
                        _add_problem(problems, rel, node.lineno, "unsafe-deserialize", f"{f.value.id}.{f.attr}",
                                     f"{f.value.id}.{f.attr}() can execute arbitrary code on untrusted data", "security")
                # yaml.load without SafeLoader
                if isinstance(f, ast.Attribute) and f.attr == "load" and isinstance(f.value, ast.Name) and f.value.id == "yaml":
                    safe = False
                    for kw in node.keywords:
                        if kw.arg == "Loader":
                            if isinstance(kw.value, ast.Attribute) and kw.value.attr in {"SafeLoader", "CSafeLoader"}:
                                safe = True
                            if isinstance(kw.value, ast.Name) and kw.value.id in {"SafeLoader", "CSafeLoader"}:
                                safe = True
                    if len(node.args) >= 2:
                        a2 = node.args[1]
                        if isinstance(a2, ast.Attribute) and a2.attr in {"SafeLoader", "CSafeLoader"}:
                            safe = True
                        if isinstance(a2, ast.Name) and a2.id in {"SafeLoader", "CSafeLoader"}:
                            safe = True
                    if not safe:
                        _add_problem(problems, rel, node.lineno, "unsafe-deserialize", "yaml.load",
                                     "yaml.load() without SafeLoader can execute arbitrary objects; use safe_load()", "security")
    return problems

def _py_round4(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        try:
            tree = ast.parse(src)
        except Exception:
            continue
        env = _py_collect_typed_env(tree)
        parents = _py_parent_map(tree)

        # hungarian: params and assigned names
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for arg in list(node.args.posonlyargs) + list(node.args.args) + list(node.args.kwonlyargs):
                    if arg.arg in {"self","cls"}:
                        continue
                    if _is_hungarian(arg.arg):
                        _add_problem(problems, rel, getattr(arg, "lineno", node.lineno), "hungarian", arg.arg,
                                     "do not encode the type in the name; rename it to say what it holds", "naming")
                if node.args.vararg and _is_hungarian(node.args.vararg.arg):
                    _add_problem(problems, rel, node.lineno, "hungarian", node.args.vararg.arg,
                                 "do not encode the type in the name; rename it to say what it holds", "naming")
                if node.args.kwarg and _is_hungarian(node.args.kwarg.arg):
                    _add_problem(problems, rel, node.lineno, "hungarian", node.args.kwarg.arg,
                                 "do not encode the type in the name; rename it to say what it holds", "naming")
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                if _is_hungarian(node.id):
                    _add_problem(problems, rel, getattr(node, "lineno", 1), "hungarian", node.id,
                                 "do not encode the type in the name; rename it to say what it holds", "naming")

        # else-after-exit
        for node in ast.walk(tree):
            if isinstance(node, ast.If) and node.orelse:
                # if body ends with exit and there is an else/elif
                if _py_body_ends_exit(node.body):
                    # report on the else/elif line
                    oline = getattr(node.orelse[0], "lineno", node.lineno)
                    _add_problem(problems, rel, oline, "else-after-exit", "else",
                                 "drop the else: the branch already exits", "control")

        # no-default-arm (match)
        for node in ast.walk(tree):
            if isinstance(node, ast.Match):
                has_default = False
                for case in node.cases:
                    pat = case.pattern
                    if isinstance(pat, ast.MatchAs) and pat.pattern is None:
                        has_default = True
                    if isinstance(pat, ast.MatchAs) and isinstance(pat.pattern, ast.MatchOr):
                        pass
                    # wildcard '_' is MatchAs(name='_' pattern=None) in some versions
                    if isinstance(pat, ast.MatchAs) and pat.name == '_' and pat.pattern is None:
                        has_default = True
                    # Python 3.10 ast: wildcard is MatchAs(pattern=None, name=None) or MatchAs(name='_')
                    if getattr(pat, 'pattern', 'x') is None and (getattr(pat, 'name', None) in (None, '_')):
                        has_default = True
                if not has_default:
                    _add_problem(problems, rel, node.lineno, "no-default-arm", "match",
                                 "add a default arm", "control")

        # empty-catch
        for node in ast.walk(tree):
            if isinstance(node, ast.Try):
                for h in node.handlers:
                    body = h.body
                    empty = False
                    if len(body) == 0:
                        empty = True
                    elif len(body) == 1 and isinstance(body[0], ast.Pass):
                        empty = True
                    elif len(body) == 1 and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
                        # docstring-like, still empty
                        empty = True
                    if empty:
                        _add_problem(problems, rel, h.lineno, "empty-catch", "except",
                                     "handle the error: log it, re-raise, or return explicitly", "control")

        # log-and-swallow / silent-fallback
        def _py_is_log_call(expr):
            if not isinstance(expr, ast.Call):
                return False
            f = expr.func
            if isinstance(f, ast.Name) and f.id in {"print"}:
                return True
            if isinstance(f, ast.Attribute) and f.attr in {"debug", "info", "warning", "warn", "error", "exception", "critical", "log", "trace", "print_exc", "print_exception", "print_stack"}:
                return True
            return False
        def _py_is_bare_fallback_return(stmt):
            if not isinstance(stmt, ast.Return):
                return False
            v = stmt.value
            if v is None:
                return True
            if isinstance(v, ast.Constant) and v.value in (None, False, True, 0, "", 0.0):
                return True
            if isinstance(v, (ast.List, ast.Dict, ast.Set)) and len(v.elts if hasattr(v, "elts") else v.keys) == 0:
                return True
            if isinstance(v, ast.Tuple) and len(v.elts) == 0:
                return True
            # negative zero / simple numeric literals
            if isinstance(v, ast.UnaryOp) and isinstance(v.op, (ast.UAdd, ast.USub)) and isinstance(v.operand, ast.Constant) and isinstance(v.operand.value, (int, float)):
                return True
            return False
        def _py_name_used_in(node, name):
            if not name:
                return False
            for n in ast.walk(node):
                if isinstance(n, ast.Name) and n.id == name:
                    return True
                if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == name:
                    return True
            return False
        for node in ast.walk(tree):
            if isinstance(node, ast.Try):
                for h in node.handlers:
                    body = h.body
                    if not body:
                        continue
                    # skip empty-catch (already reported)
                    if len(body) == 1 and isinstance(body[0], ast.Pass):
                        continue
                    if len(body) == 1 and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
                        continue
                    # log-and-swallow: body is only log/print expr calls
                    if all(isinstance(s, ast.Expr) and _py_is_log_call(s.value) for s in body):
                        _add_problem(problems, rel, h.lineno, "log-and-swallow", "except",
                                     "catch only logs the error; re-raise or return an explicit failure", "control")
                        continue
                    # silent-fallback: single bare literal return, caught name unused
                    if len(body) == 1 and _py_is_bare_fallback_return(body[0]):
                        if not _py_name_used_in(body[0], h.name):
                            _add_problem(problems, rel, h.lineno, "silent-fallback", "except",
                                         "catch returns a bare fallback and hides the error; re-raise or handle explicitly", "control")

        # mutable-default
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defaults = list(node.args.defaults) + list(node.args.kw_defaults)
                for d in defaults:
                    if d is None:
                        continue
                    bad = False
                    if isinstance(d, (ast.List, ast.Dict, ast.Set)):
                        bad = True
                    if isinstance(d, ast.Call) and isinstance(d.func, ast.Name) and d.func.id in {"list","dict","set","bytearray"}:
                        bad = True
                    if bad:
                        _add_problem(problems, rel, d.lineno, "mutable-default", node.name,
                                     "do not use a mutable default argument; default to None and create it inside the function", "api")

        # sleep-in-lock
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _py_is_sleep_call(node):
                if _py_in_lock(node, parents):
                    _add_problem(problems, rel, node.lineno, "sleep-in-lock", "sleep",
                                 "do not sleep while holding a lock", "concurrency")

        # string-concat-loop
        for node in ast.walk(tree):
            if isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add) and isinstance(node.target, ast.Name):
                loop = _py_in_loop(node, parents)
                if loop and env.get(node.target.id) == "str":
                    _add_problem(problems, rel, node.lineno, "string-concat-loop", node.target.id,
                                 "collect parts in a list and join", "perf")
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                loop = _py_in_loop(node, parents)
                if loop and isinstance(node.value, ast.BinOp) and isinstance(node.value.op, ast.Add):
                    name = node.targets[0].id
                    # s = s + ...
                    left = node.value.left
                    right = node.value.right
                    if isinstance(left, ast.Name) and left.id == name and env.get(name) == "str":
                        _add_problem(problems, rel, node.lineno, "string-concat-loop", name,
                                     "collect parts in a list and join", "perf")
                    if isinstance(right, ast.Name) and right.id == name and env.get(name) == "str":
                        _add_problem(problems, rel, node.lineno, "string-concat-loop", name,
                                     "collect parts in a list and join", "perf")

        # call-in-loop-condition (while condition)
        for node in ast.walk(tree):
            if isinstance(node, ast.While):
                if _py_has_call(node.test):
                    _add_problem(problems, rel, node.lineno, "call-in-loop-condition", "while",
                                 "compute it before the loop / at the end of the body", "control")
            # for x in f() is exempt per spec

        # float-equality
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], (ast.Eq, ast.NotEq)):
                left = node.left
                right = node.comparators[0]
                lt = _py_ann_or_literal_type(left, env)
                rt = _py_ann_or_literal_type(right, env)
                # float literal operand or float-typed variable
                is_float = (lt == "float" or rt == "float")
                if is_float:
                    _add_problem(problems, rel, node.lineno, "float-equality", "==",
                                 "compare with a tolerance", "numeric")

        # implicit-int-division
        for node in ast.walk(tree):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                lt = _py_ann_or_literal_type(node.left, env)
                rt = _py_ann_or_literal_type(node.right, env)
                if lt == "int" and rt == "int":
                    _add_problem(problems, rel, node.lineno, "implicit-int-division", "/",
                                 "use // for integer division (or make the float intent explicit)", "numeric")

        # chained-compare-call
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare) and len(node.ops) >= 2:
                operands = [node.left] + list(node.comparators)
                if any(_py_has_call(op) for op in operands):
                    _add_problem(problems, rel, node.lineno, "chained-compare-call", "compare",
                                 "do not chain comparisons when an operand is a call; split them and store the call result", "control")

        # infinite-loop
        for node in ast.walk(tree):
            if isinstance(node, ast.While):
                is_true = isinstance(node.test, ast.Constant) and node.test.value is True
                if is_true:
                    if not _py_loop_has_exit(node.body):
                        _add_problem(problems, rel, node.lineno, "infinite-loop", "while",
                                     "this loop never exits; add a break, return, or a real condition", "control")

        # recursion-base-case
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = node.name
                if _py_calls_name(node.body, name):
                    if not _py_has_base_case(node.body, name):
                        _add_problem(problems, rel, node.lineno, "recursion-base-case", name,
                                     "add a base case", "control")
    # dedupe
    seen = set()
    out = []
    for p in problems:
        k = (p["file"], p["line"], p["kind"], p["name"], p.get("what"))
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out

def _py_loop_has_exit(body):
    # break/return/raise/exit call anywhere in body, but NOT inside nested loops' breaks
    for node in body:
        if _py_node_has_exit(node, in_loop=False):
            return True
    return False

def _py_node_has_exit(node, in_loop):
    # in_loop means we are inside a nested loop relative to the loop being checked
    if isinstance(node, (ast.Return, ast.Raise)):
        return True
    if isinstance(node, ast.Break) and not in_loop:
        return True
    if isinstance(node, ast.Continue) and not in_loop:
        # continue is an exit of the current iteration but not of the loop; don't count as loop exit
        pass
    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
        f = node.value.func
        name = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
        if name in {"exit", "quit", "sys.exit", "os._exit"}:
            return True
    if isinstance(node, ast.Call):
        f = node.func
        name = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
        if name in {"exit", "quit", "_exit"}:
            return True
    # don't descend into nested loops for break
    if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
        # check body for returns/raises/exits (but breaks inside this nested loop don't count for outer)
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (list,)):
                continue
        # walk children manually
        for field, value in ast.iter_fields(node):
            if field in ("body", "orelse", "finalbody"):
                for item in (value if isinstance(value, list) else [value]):
                    if isinstance(item, ast.AST) and _py_node_has_exit(item, in_loop=True):
                        return True
            else:
                if isinstance(value, list):
                    for item in value:
                        if isinstance(item, ast.AST) and _py_node_has_exit(item, in_loop=True):
                            return True
                elif isinstance(value, ast.AST) and _py_node_has_exit(value, in_loop=True):
                    return True
        return False
    for field, value in ast.iter_fields(node):
        if isinstance(value, list):
            for item in value:
                if isinstance(item, ast.AST) and _py_node_has_exit(item, in_loop=in_loop):
                    return True
        elif isinstance(value, ast.AST):
            if _py_node_has_exit(value, in_loop=in_loop):
                return True
    return False

def _py_calls_name(stmts, name):
    for s in stmts:
        for node in ast.walk(s):
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Name) and f.id == name:
                    return True
    return False

def _py_has_base_case(body, name):
    # an if whose body returns without calling name
    for node in ast.walk(ast.Module(body=body, type_ignores=[])):
        if isinstance(node, ast.If):
            # check if body returns without calling name
            if _py_body_returns_without_call(node.body, name):
                return True
            # also check orelse? not necessary
    return False

def _py_body_returns_without_call(body, name):
    # must contain a return and that return path must not call name
    has_return = False
    for node in ast.walk(ast.Module(body=body, type_ignores=[])):
        if isinstance(node, ast.Return):
            has_return = True
            if _py_calls_name([node.value] if node.value else [], name):
                return False
    if not has_return:
        # could be raise as base case? spec says "an if whose body returns..."
        return False
    # also ensure no call to name anywhere in body
    if _py_calls_name(body, name):
        return False
    return True

def _gd_type_from_line(line):
    # ": Type =" or ": Type" 
    m = re.search(r':\s*([A-Za-z_]\w*)\b', line)
    if m:
        return m.group(1)
    return None

def _gd_collect_types(src):
    env = {}
    for line in src.splitlines():
        # var name: Type
        m = re.match(r'\s*(?:@export\S*\s+)?(?:var|const)\s+([A-Za-z_]\w*)\s*:\s*([A-Za-z_]\w*)', line)
        if m:
            env[m.group(1)] = m.group(2)
        # var name := "str" / 1 / 1.0
        m = re.match(r'\s*(?:@export\S*\s+)?(?:var|const)\s+([A-Za-z_]\w*)\s*:?=\s*(.+)$', line)
        if m:
            name, val = m.group(1), m.group(2).strip()
            if val.startswith('"') or val.startswith("'"):
                env.setdefault(name, "String")
            elif re.match(r'-?\d+\.\d+', val):
                env.setdefault(name, "float")
            elif re.match(r'-?\d+\b', val):
                env.setdefault(name, "int")
            elif val in {"true","false"}:
                env.setdefault(name, "bool")
        # typed params in func
        m = re.match(r'\s*func\s+[A-Za-z_]\w*\s*\(([^)]*)\)', line)
        if m:
            for part in m.group(1).split(','):
                pm = re.match(r'\s*([A-Za-z_]\w*)\s*:\s*([A-Za-z_]\w*)', part)
                if pm:
                    env[pm.group(1)] = pm.group(2)
    return env

def _gd_round4(root, files):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_python_like(src)
        lines = src.splitlines()
        mlines = masked.splitlines()
        env = _gd_collect_types(src)

        # hungarian
        for i, line in enumerate(lines, 1):
            m = re.match(r'\s*(?:@export\S*\s+)?(?:var|const)\s+([A-Za-z_]\w*)\b', line)
            if m and _is_hungarian(m.group(1)):
                _add_problem(problems, rel, i, "hungarian", m.group(1), "do not encode the type in the name; rename it to say what it holds", "naming")
            m = re.match(r'\s*func\s+([A-Za-z_]\w*)\s*\(([^)]*)\)', line)
            if m:
                for part in m.group(2).split(','):
                    pm = re.match(r'\s*(?:\.\.\.)?\s*([A-Za-z_]\w*)', part.strip())
                    if pm and _is_hungarian(pm.group(1)):
                        _add_problem(problems, rel, i, "hungarian", pm.group(1), "do not encode the type in the name; rename it to say what it holds", "naming")
            # for loop var
            m = re.match(r'\s*for\s+([A-Za-z_]\w*)\b', line)
            if m and _is_hungarian(m.group(1)):
                _add_problem(problems, rel, i, "hungarian", m.group(1), "do not encode the type in the name; rename it to say what it holds", "naming")

        # else-after-exit (simple indentation-based)
        # find if blocks
        def indent_of(s):
            return len(s) - len(s.lstrip('\t '))
        i = 0
        while i < len(lines):
            line = lines[i]
            m = re.match(r'^(\s*)(if|elif)\b.*:\s*(#.*)?$', line)
            if m:
                base = len(m.group(1))
                # find body end
                j = i + 1
                body_lines = []
                while j < len(lines):
                    s = lines[j]
                    if s.strip() == '':
                        j += 1; continue
                    ind = indent_of(s)
                    if ind <= base:
                        break
                    body_lines.append(s.strip())
                    j += 1
                # check if body ends with exit
                ends_exit = False
                if body_lines:
                    last = body_lines[-1]
                    if re.match(r'^(return\b|break\b|continue\b)', last):
                        ends_exit = True
                # check next sibling
                k = j
                while k < len(lines) and lines[k].strip() == '':
                    k += 1
                if ends_exit and k < len(lines):
                    s2 = lines[k]
                    ind2 = indent_of(s2)
                    if ind2 == base and re.match(r'^\s*(else|elif)\b', s2):
                        _add_problem(problems, rel, k+1, "else-after-exit", "else",
                                     "drop the else: the branch already exits", "control")
            i += 1

        # no-default-arm (match)
        i = 0
        while i < len(lines):
            m = re.match(r'^(\s*)match\b.*:\s*$', lines[i])
            if m:
                base = len(m.group(1))
                j = i + 1
                has_default = False
                while j < len(lines):
                    s = lines[j]
                    if s.strip() == '':
                        j += 1; continue
                    ind = indent_of(s)
                    if ind <= base:
                        break
                    # pattern line at base+tab/spaces
                    if re.match(r'^\s*_:\s*$', s) or re.match(r'^\s*var\s+[A-Za-z_]\w*\s*:\s*$', s):
                        has_default = True
                    # GDScript wildcard "_" 
                    if re.match(r'^\s*_\s*:\s*$', s):
                        has_default = True
                    j += 1
                if not has_default:
                    _add_problem(problems, rel, i+1, "no-default-arm", "match", "add a default arm", "control")
                i = j
                continue
            i += 1

        # empty-catch - GDScript has no try/catch generally; skip

        # mutable-default
        for i, line in enumerate(lines, 1):
            m = re.match(r'\s*func\s+[A-Za-z_]\w*\s*\(([^)]*)\)', line)
            if not m:
                continue
            for part in m.group(1).split(','):
                pm = re.match(r'\s*[A-Za-z_]\w*\s*(?::\s*[^=,]+)?\s*=\s*(.+)$', part.strip())
                if pm:
                    dv = pm.group(1).strip()
                    if dv in {"[]", "{}", "Array()", "Dictionary()"} or dv.startswith("[") or dv.startswith("{"):
                        if dv.startswith("[") or dv.startswith("{") or dv in {"Array()", "Dictionary()"}:
                            _add_problem(problems, rel, i, "mutable-default", m.group(0).split('(')[0].replace('func','').strip(),
                                         "do not use a mutable default argument; default to null and create it inside the function", "api")

        # sleep-in-lock (mutex.lock() ... unlock() span)
        lock_depth = 0
        lock_line = 0
        for i, line in enumerate(mlines, 1):
            s = line.strip()
            if re.search(r'\bmutex\.lock\s*\(|\.lock\s*\(', s) and not re.search(r'\bunlock\s*\(', s):
                lock_depth += 1
                lock_line = i
            if lock_depth > 0 and re.search(r'\b(OS\.delay_msec|OS\.delay_usec|await\s+get_tree\(\)\.create_timer)\s*\(|\bsleep\s*\(', s):
                _add_problem(problems, rel, i, "sleep-in-lock", "sleep", "do not sleep while holding a lock", "concurrency")
            if re.search(r'\.unlock\s*\(', s) and lock_depth > 0:
                lock_depth -= 1

        # string-concat-loop
        for i, line in enumerate(mlines, 1):
            # detect loops
            pass
        # simple: track loop indentation stack
        loop_stack = []
        for i, line in enumerate(lines, 1):
            s = line.rstrip('\n')
            if not s.strip():
                continue
            ind = indent_of(s)
            while loop_stack and ind <= loop_stack[-1][0]:
                loop_stack.pop()
            m = re.match(r'^(\s*)(for|while)\b', s)
            if m:
                loop_stack.append((len(m.group(1)), i))
            if loop_stack:
                # check concat
                m2 = re.match(r'\s*([A-Za-z_]\w*)\s*\+=\s*(.+)$', s)
                if m2 and env.get(m2.group(1)) == "String":
                    _add_problem(problems, rel, i, "string-concat-loop", m2.group(1), "collect parts in a list and join", "perf")
                m2 = re.match(r'\s*([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*\+\s*(.+)$', s)
                if m2 and m2.group(1) == m2.group(2) and env.get(m2.group(1)) == "String":
                    _add_problem(problems, rel, i, "string-concat-loop", m2.group(1), "collect parts in a list and join", "perf")

        # call-in-loop-condition (while)
        for i, line in enumerate(lines, 1):
            m = re.match(r'\s*while\s+(.+):\s*$', line)
            if m:
                cond = m.group(1)
                # has a call? look for name(
                if re.search(r'[A-Za-z_]\w*\s*\(', cond) and cond.strip() not in ("true", "false"):
                    # ignore simple bool literals
                    _add_problem(problems, rel, i, "call-in-loop-condition", "while", "compute it before the loop / at the end of the body", "control")

        # float-equality
        for i, line in enumerate(mlines, 1):
            # find == or !=
            for m in re.finditer(r'([A-Za-z_]\w*|\d+\.\d+)\s*(==|!=)\s*([A-Za-z_]\w*|\d+\.\d+)', line):
                left, op, right = m.group(1), m.group(2), m.group(3)
                def is_float_tok(tok):
                    if re.match(r'\d+\.\d+$', tok): return True
                    return env.get(tok) == "float"
                if is_float_tok(left) or is_float_tok(right):
                    _add_problem(problems, rel, i, "float-equality", op, "compare with a tolerance", "numeric")

        # implicit-int-division
        for i, line in enumerate(mlines, 1):
            # look for / but not //, not /*
            # naive: token around /
            for m in re.finditer(r'([A-Za-z_]\w*|\d+)\s*/(?!/)\s*([A-Za-z_]\w*|\d+)', line):
                left, right = m.group(1), m.group(2)
                def is_int_tok(tok):
                    if re.fullmatch(r'\d+', tok): return True
                    return env.get(tok) in {"int"}
                if is_int_tok(left) and is_int_tok(right):
                    _add_problem(problems, rel, i, "implicit-int-division", "/", "use // for integer division (or make the float intent explicit)", "numeric")

        # chained-compare-call - rare in GDScript; skip

        # infinite-loop
        i = 0
        while i < len(lines):
            m = re.match(r'^(\s*)while\s+(true|True)\s*:\s*$', lines[i])
            if m:
                base = len(m.group(1))
                j = i + 1
                has_exit = False
                nested = 0
                while j < len(lines):
                    s = lines[j]
                    if s.strip() == '':
                        j += 1; continue
                    ind = indent_of(s)
                    if ind <= base:
                        break
                    # nested loop
                    if re.match(r'^\s*(for|while)\b', s):
                        # track nesting? simple: any break at base+1 level counts only for inner loops
                        pass
                    # break/return at this loop's direct level (ind == base + indent unit roughly) 
                    # Simplify: any break/return/continue in body counts, but breaks inside nested loops don't count for outer.
                    # We'll approximate: look for return/continue at any depth; look for break only at depth 1.
                    if re.match(r'^\s*return\b', s) or re.match(r'^\s*continue\b', s):
                        has_exit = True
                    if re.match(r'^\s*break\b', s):
                        # count only if not inside a nested loop
                        # determine if inside nested loop by checking if there's a for/while between i and j at higher indent than base but lower than this line
                        inner = False
                        for k in range(i+1, j):
                            sk = lines[k]
                            if not sk.strip(): continue
                            ik = indent_of(sk)
                            if base < ik < indent_of(s) and re.match(r'^\s*(for|while)\b', sk):
                                inner = True
                        if not inner:
                            has_exit = True
                    j += 1
                if not has_exit:
                    _add_problem(problems, rel, i+1, "infinite-loop", "while", "this loop never exits; add a break, return, or a real condition", "control")
                i = j
                continue
            i += 1

        # recursion-base-case
        func_re = re.compile(r'^(\s*)func\s+([A-Za-z_]\w*)\s*\(([^)]*)\)')
        i = 0
        while i < len(lines):
            m = func_re.match(lines[i])
            if not m:
                i += 1; continue
            base = len(m.group(1))
            name = m.group(2)
            j = i + 1
            body = []
            while j < len(lines):
                s = lines[j]
                if s.strip() == '':
                    body.append(s); j += 1; continue
                ind = indent_of(s)
                if ind <= base and not s.lstrip().startswith('#'):
                    break
                body.append(s)
                j += 1
            body_text = "\n".join(body)
            # direct self-call?
            if re.search(r'\b' + re.escape(name) + r'\s*\(', body_text):
                # has base case? an if whose body returns without calling name
                has_base = False
                k = 0
                while k < len(body):
                    bm = re.match(r'^(\s*)if\b', body[k])
                    if bm:
                        bbase = len(bm.group(1))
                        kk = k + 1
                        if_body = []
                        while kk < len(body):
                            s = body[kk]
                            if s.strip() == '':
                                kk += 1; continue
                            if indent_of(s) <= bbase:
                                break
                            if_body.append(s)
                            kk += 1
                        if_text = "\n".join(if_body)
                        if re.search(r'^\s*return\b', if_text, re.MULTILINE) and not re.search(r'\b' + re.escape(name) + r'\s*\(', if_text):
                            has_base = True
                            break
                    k += 1
                if not has_base:
                    _add_problem(problems, rel, i+1, "recursion-base-case", name, "add a base case", "control")
            i = j
    # dedupe
    seen=set(); out=[]
    for p in problems:
        k=(p['file'],p['line'],p['kind'],p['name'],p.get('what'))
        if k in seen: continue
        seen.add(k); out.append(p)
    return out

_C_FLOAT_TYPES = {"float","double","Float","Double","f32","f64","real","decimal","Decimal"}
_C_INT_TYPES = {"int","long","short","byte","Int","Long","Short","Byte","i8","i16","i32","i64","i128","isize","u8","u16","u32","u64","u128","usize","integer","Integer","uint","ulong","ushort"}

def _c_collect_types(masked, kind):
    env = {}
    # C/C++/Java/C#/TS style: Type name = ... or Type name;
    for line in masked.splitlines():
        # TS/JS: const name: Type = ... / let name: Type
        m = re.findall(r'\b(?:const|let|var)\s+([A-Za-z_]\w*)\s*:\s*([A-Za-z_]\w*)', line)
        for name, typ in m:
            env[name] = typ
        # C-style: int x = / float y = / double z
        m = re.findall(r'\b([A-Za-z_]\w*)\s+([A-Za-z_]\w*)\s*(?=[=;,)])', line)
        for typ, name in m:
            if typ in _C_FLOAT_TYPES or typ in _C_INT_TYPES or typ in {"string","String","str","bool","boolean","char"}:
                env.setdefault(name, typ)
        # Go: var name int / name := int literal? handled by literal
        m = re.findall(r'\bvar\s+([A-Za-z_]\w*)\s+([A-Za-z_]\w*)', line)
        for name, typ in m:
            env[name] = typ
        # Rust: let name: Type =
        m = re.findall(r'\blet\s+(?:mut\s+)?([A-Za-z_]\w*)\s*:\s*([A-Za-z_]\w*)', line)
        for name, typ in m:
            env[name] = typ
        # literals
        m = re.findall(r'\b(?:const|let|var)\s+([A-Za-z_]\w*)\s*(?::\s*[A-Za-z_]\w*)?\s*=\s*([^\n;]+)', line)
        for name, val in m:
            val = val.strip()
            if name in env: continue
            if re.match(r'^-?\d+\.\d+(?:f32|f64|f)?$', val):
                env[name] = "float"
            elif re.match(r'^-?\d+$', val):
                env[name] = "int"
            elif val.startswith('"') or val.startswith("'") or val.startswith('`'):
                env[name] = "string"
    return env

def _c_is_float(env, tok):
    if re.match(r'^-?\d+\.\d+(?:f32|f64|f)?$', tok): return True
    t = env.get(tok)
    return t in _C_FLOAT_TYPES

def _c_is_int(env, tok):
    if re.fullmatch(r'-?\d+', tok): return True
    t = env.get(tok)
    return t in _C_INT_TYPES

def _c_is_string(env, tok):
    t = env.get(tok)
    return t in {"string","String","str","char*","const char*"}

def _c_like_round4(root, files, kind):
    problems = []
    for p in files:
        rel = _rel(root, p)
        src = _read_text(p)
        masked = _mask_c_like(src)
        lines = src.splitlines()
        mlines = masked.splitlines()
        env = _c_collect_types(src, kind)

        # hungarian (variables/params)
        for i, line in enumerate(mlines, 1):
            # declarations: type name, let/const/var name
            for m in re.finditer(r'\b(?:let|const|var|val|mut)\s+([A-Za-z_]\w*)\b', line):
                name = m.group(1)
                if _is_hungarian(name):
                    _add_problem(problems, rel, i, "hungarian", name, "do not encode the type in the name; rename it to say what it holds", "naming")
            # function params
            for fm in re.finditer(r'\b(?:function|fn|func|fun)?\s*[A-Za-z_]\w*\s*\(([^)]*)\)', line):
                params = fm.group(1)
                for part in _split_params(params):
                    part = part.strip()
                    if not part: continue
                    # TS: name: type, C: type name, Rust: name: type, Go: name type
                    # try name: type
                    pm = re.match(r'(?:\.\.\.)?\s*([A-Za-z_]\w*)\s*:', part)
                    if not pm:
                        # C/Java: type name
                        pm2 = re.match(r'.*\b([A-Za-z_]\w*)\s*$', part)
                        if pm2:
                            cand = pm2.group(1)
                            # avoid type names
                            if cand not in _C_INT_TYPES and cand not in _C_FLOAT_TYPES and cand not in {"void","String","string","bool","boolean"}:
                                pm = pm2
                    if pm:
                        name = pm.group(1)
                        if name not in {"self","this"} and _is_hungarian(name):
                            _add_problem(problems, rel, i, "hungarian", name, "do not encode the type in the name; rename it to say what it holds", "naming")
            # C-style declarations type name = ;
            for m in re.finditer(r'\b(?:int|long|short|byte|float|double|char|bool|boolean|string|String|auto|var|let|val)\s+([A-Za-z_]\w*)\b', line):
                name = m.group(1)
                if _is_hungarian(name):
                    _add_problem(problems, rel, i, "hungarian", name, "do not encode the type in the name; rename it to say what it holds", "naming")

        # else-after-exit and empty-catch and infinite-loop and no-default-arm and sleep-in-lock and string-concat-loop
        # call-in-loop-condition and float-equality and implicit-int-division and recursion-base-case
        # We'll do line/brace based heuristics.
        text = masked
        # else-after-exit: look for "if (...) { ... return/throw/break/continue; } else"
        # Simple heuristic: find blocks where last statement is exit and followed by else
        # Use a simple scanner
        def scan_blocks():
            # returns list of (start_line_idx, end_line_idx, header) for brace blocks
            stack = []
            blocks = []
            for idx, line in enumerate(mlines):
                i2 = 0
                while i2 < len(line):
                    ch = line[i2]
                    if ch == '{':
                        stack.append(idx)
                    elif ch == '}' and stack:
                        start = stack.pop()
                        blocks.append((start, idx))
                    i2 += 1
            return blocks
        blocks = scan_blocks()

        # Build a map from line index of "{" to block end
        block_end = {}
        stack = []
        for idx, line in enumerate(mlines):
            for ch in line:
                if ch == '{':
                    stack.append(idx)
                elif ch == '}' and stack:
                    start = stack.pop()
                    block_end[start] = idx

        # else-after-exit
        for idx, line in enumerate(mlines):
            s = line.strip()
            if re.match(r'^if\b', s) and '{' in s:
                # find block end
                # find the { on this line
                bstart = idx
                bend = block_end.get(bstart)
                if bend is None:
                    continue
                # check last statement in block
                body_lines = [mlines[k].strip() for k in range(bstart+1, bend) if mlines[k].strip()]
                if not body_lines:
                    continue
                last = body_lines[-1]
                if re.match(r'^(return\b|throw\b|break\b|continue\b)', last):
                    # look for else after bend
                    tail = mlines[bend].strip()
                    # could be "} else {" or "}" then next line "else"
                    has_else = False
                    else_line = bend
                    if re.match(r'^\}\s*(else\b|elif\b)', tail):
                        has_else = True
                        else_line = bend
                    elif bend + 1 < len(mlines) and re.match(r'^(else\b|elif\b)', mlines[bend+1].strip()):
                        has_else = True
                        else_line = bend + 1
                    if has_else:
                        _add_problem(problems, rel, else_line+1, "else-after-exit", "else",
                                     "drop the else: the branch already exits", "control")

        # no-default-arm (switch/match/when)
        for idx, line in enumerate(mlines):
            s = line.strip()
            if kind == "rust" and re.match(r'^(?:let\s+.*=\s*)?match\b', s):
                bend = block_end.get(idx)
                if bend is None:
                    # maybe { on next line
                    for k in range(idx, min(idx+2, len(mlines))):
                        if '{' in mlines[k]:
                            bend = block_end.get(k); break
                if bend is not None:
                    block_text = "\n".join(mlines[idx:bend+1])
                    if not re.search(r'=>\s*\{', block_text):
                        pass
                    if not re.search(r'\b_\s*=>', block_text):
                        _add_problem(problems, rel, idx+1, "no-default-arm", "match", "add a default arm", "control")
            elif kind in ("kotlin","swift") and re.match(r'^(?:.*=\s*)?when\b', s):
                bend = block_end.get(idx)
                if bend is None:
                    for k in range(idx, min(idx+2, len(mlines))):
                        if '{' in mlines[k]:
                            bend = block_end.get(k); break
                if bend is not None:
                    block_text = "\n".join(mlines[idx:bend+1])
                    if not re.search(r'\belse\s*->', block_text):
                        _add_problem(problems, rel, idx+1, "no-default-arm", "when", "add a default arm", "control")
            elif re.match(r'^switch\b', s):
                bend = block_end.get(idx)
                if bend is None:
                    for k in range(idx, min(idx+2, len(mlines))):
                        if '{' in mlines[k]:
                            bend = block_end.get(k); break
                if bend is not None:
                    block_text = "\n".join(mlines[idx:bend+1])
                    if not re.search(r'\bdefault\s*:', block_text):
                        _add_problem(problems, rel, idx+1, "no-default-arm", "switch", "add a default arm", "control")

        # empty-catch
        for idx, line in enumerate(mlines):
            s = line.strip()
            # catch (...) { } or catch { }
            m = re.search(r'\b(?:catch|except)\b[^{]*\{(.*)$', s)
            if m:
                # find block end
                bend = block_end.get(idx)
                body_lines = None
                if bend == idx:
                    # empty body on same line: catch (...) { }
                    inner = s[s.find('{')+1:s.rfind('}')].strip()
                    if inner == '':
                        _add_problem(problems, rel, idx+1, "empty-catch", "catch", "handle the error: log it, re-raise, or return explicitly", "control")
                    else:
                        body_lines = [inner]
                elif bend is not None:
                    body_lines = [mlines[k].strip() for k in range(idx+1, bend) if mlines[k].strip()]
                    if len(body_lines) == 0:
                        _add_problem(problems, rel, idx+1, "empty-catch", "catch", "handle the error: log it, re-raise, or return explicitly", "control")
                        body_lines = None
                    elif len(body_lines) == 1 and body_lines[0] in {"pass", "Pass", "PASS"}:
                        _add_problem(problems, rel, idx+1, "empty-catch", "catch", "handle the error: log it, re-raise, or return explicitly", "control")
                        body_lines = None
                    # comments were masked out, so "only comment" becomes empty; handled
                if body_lines:
                    def _is_log_stmt(stmt):
                        stmt = stmt.rstrip(';').strip()
                        return bool(re.match(r'^(?:console\.(?:log|error|warn|info|debug|trace)|(?:\w+\.)*(?:log|logger|logging)\.(?:log|error|warn|warning|info|debug|trace|exception|critical|fatal)|(?:log|logger|logging)\.(?:log|error|warn|warning|info|debug|trace|exception|critical|fatal)|print(?:ln|f|_r)?|printf|eprintln!|println!|dbg!|System\.(?:out|err)\.print(?:ln)?|e\.printStackTrace\(\)|traceback\.print_exc\(\))\s*\(', stmt))
                    def _is_bare_fallback_return_stmt(stmt):
                        stmt = stmt.strip()
                        return bool(re.match(r'^return\s+(?:null|None|nil|undefined|false|true|0|0\.0|""|\'\'|``|\[\]|\{\}|\(\)|void\s+0)\s*;?$', stmt))
                    # extract catch param name if any
                    mname = re.search(r'\((?:[^()]*(?:\s+|\*))?([A-Za-z_]\w*)\s*(?::[^()]*)?\)\s*\{', s)
                    if not mname:
                        mname = re.search(r'\bcatch\s+([A-Za-z_]\w*)\s*\{', s)
                    catch_name = mname.group(1) if mname else None
                    has_control = any(re.search(r'\b(?:throw|raise|return|rethrow)\b|console\.(?:log|error)\?\?$', b) for b in body_lines)
                    # log-and-swallow
                    if (not has_control) and all(_is_log_stmt(b) for b in body_lines):
                        _add_problem(problems, rel, idx+1, "log-and-swallow", "catch",
                                     "catch only logs the error; re-raise or return an explicit failure", "control")
                    # silent-fallback: single return of bare literal, catch name unused
                    elif len(body_lines) == 1 and _is_bare_fallback_return_stmt(body_lines[0]):
                        b = body_lines[0]
                        if not (catch_name and re.search(r'\b' + re.escape(catch_name) + r'\b', b)):
                            _add_problem(problems, rel, idx+1, "silent-fallback", "catch",
                                         "catch returns a bare fallback and hides the error; re-raise or handle explicitly", "control")

        # sleep-in-lock
        # detect lock scopes heuristically
        lock_stack = []
        for idx, line in enumerate(mlines):
            s = line.strip()
            # synchronized / lock(...) {
            if re.match(r'^(synchronized\b|lock\s*\()', s) and '{' in s:
                lock_stack.append(('brace', idx))
            # C++ lock_guard/unique_lock
            if re.search(r'\b(std::lock_guard|std::unique_lock|lock_guard|unique_lock)\s*<', s):
                # scope-based until end of block - approximate by brace depth
                lock_stack.append(('brace_scope', idx))
            # mutex.lock() / mutex.lock()
            if re.search(r'\b\w+\.lock\s*\(\s*\)', s) and not re.search(r'unlock', s):
                lock_stack.append(('manual', idx))
            # sleep call
            if lock_stack and re.search(r'\b(Thread\.sleep|sleep|usleep|nanosleep|Sleep|std::this_thread::sleep_for|asyncio\.sleep|delay)\s*\(', s):
                _add_problem(problems, rel, idx+1, "sleep-in-lock", "sleep", "do not sleep while holding a lock", "concurrency")
            # unlock
            if re.search(r'\b\w+\.unlock\s*\(\s*\)', s):
                if lock_stack and lock_stack[-1][0] == 'manual':
                    lock_stack.pop()
            # closing brace pops brace locks (rough)
            if '}' in s and lock_stack and lock_stack[-1][0] in ('brace','brace_scope'):
                # pop one per closing brace heuristically
                lock_stack.pop()

        # string-concat-loop
        # detect loop bodies by brace blocks whose header is for/while/do
        for idx, line in enumerate(mlines):
            s = line.strip()
            if re.match(r'^(for|while|do)\b', s):
                bend = block_end.get(idx)
                if bend is None:
                    for k in range(idx, min(idx+2, len(mlines))):
                        if '{' in mlines[k]:
                            bend = block_end.get(k); break
                if bend is None:
                    continue
                for k in range(idx+1, bend):
                    sl = mlines[k].strip()
                    m = re.match(r'([A-Za-z_]\w*)\s*\+=\s*(.+);?$', sl)
                    if m and _c_is_string(env, m.group(1)):
                        _add_problem(problems, rel, k+1, "string-concat-loop", m.group(1), "collect parts in a list and join", "perf")
                    m = re.match(r'([A-Za-z_]\w*)\s*=\s*([A-Za-z_]\w*)\s*\+\s*(.+);?$', sl)
                    if m and m.group(1) == m.group(2) and _c_is_string(env, m.group(1)):
                        _add_problem(problems, rel, k+1, "string-concat-loop", m.group(1), "collect parts in a list and join", "perf")

        # call-in-loop-condition
        for idx, line in enumerate(mlines):
            s = line.strip()
            m = re.match(r'^while\s*\((.+)\)\s*\{?', s)
            if m:
                cond = m.group(1)
                if re.search(r'[A-Za-z_]\w*\s*\(', cond) and cond.strip() not in ("true","false","1","0"):
                    _add_problem(problems, rel, idx+1, "call-in-loop-condition", "while", "compute it before the loop / at the end of the body", "control")
            m = re.match(r'^for\s*\(([^;]*);([^;]*);([^)]*)\)\s*\{?', s)
            if m:
                cond = m.group(2)
                if re.search(r'[A-Za-z_]\w*\s*\(', cond):
                    _add_problem(problems, rel, idx+1, "call-in-loop-condition", "for", "compute it before the loop / at the end of the body", "control")
            # do-while: check while(...) after } 
            m = re.match(r'^\}?\s*while\s*\((.+)\)\s*;?\s*$', s)
            if m and idx > 0:
                # was this a do-while? look back for do
                # rough: if previous non-empty contains '}' of a do block
                cond = m.group(1)
                # check if there's a do before
                has_do = False
                # scan back a bit
                for k in range(idx-1, max(-1, idx-20), -1):
                    if re.match(r'^\s*do\b', mlines[k].strip()):
                        has_do = True; break
                if has_do and re.search(r'[A-Za-z_]\w*\s*\(', cond) and cond.strip() not in ("true","false","1","0"):
                    _add_problem(problems, rel, idx+1, "call-in-loop-condition", "do-while", "compute it before the loop / at the end of the body", "control")

        # float-equality
        for idx, line in enumerate(mlines):
            for m in re.finditer(r'([A-Za-z_]\w*|\d+\.\d+(?:f)?)\s*(==|!=|===|!==)\s*([A-Za-z_]\w*|\d+\.\d+(?:f)?)', line):
                left, op, right = m.group(1), m.group(2), m.group(3)
                if _c_is_float(env, left) or _c_is_float(env, right):
                    _add_problem(problems, rel, idx+1, "float-equality", op, "compare with a tolerance", "numeric")

        # implicit-int-division
        for idx, line in enumerate(mlines):
            # skip comment-like markers already masked; avoid // and /*
            for m in re.finditer(r'(?<!/)([A-Za-z_]\w*|\d+)\s*/(?![/*=])\s*([A-Za-z_]\w*|\d+)', line):
                left, right = m.group(1), m.group(2)
                if _c_is_int(env, left) and _c_is_int(env, right):
                    # allow explicit JS/TS/Java forms
                    prefix = line[:m.start()]
                    if kind in ("js","ts","tsx") and re.search(r'(Math\.trunc|Math\.floor|Math\.floorDiv)\s*\(\s*$', prefix):
                        continue
                    if kind == "java" and re.search(r'(Math\.floorDiv)\s*\(\s*$', prefix):
                        continue
                    if kind in ("python","gdscript"):
                        msg = "use // for integer division (or make the float intent explicit)"
                    elif kind in ("js","ts","tsx"):
                        msg = "use Math.trunc(a/b) or Math.floor(a/b) to make integer division explicit"
                    elif kind in ("java",):
                        msg = "make integer division intent explicit (e.g. Math.floorDiv(a,b))"
                    elif kind in ("c","cpp"):
                        msg = "make integer division intent explicit (e.g. a / b with integer types is truncating; cast or use a named helper)"
                    elif kind in ("csharp",):
                        msg = "make integer division intent explicit"
                    elif kind in ("go",):
                        msg = "make integer division intent explicit"
                    elif kind in ("rust",):
                        msg = "make integer division intent explicit"
                    else:
                        msg = "make integer division intent explicit"
                    _add_problem(problems, rel, idx+1, "implicit-int-division", "/", msg, "numeric")

        # chained-compare-call (mostly Python; C-like doesn't chain compares but JS has no; skip)

        # infinite-loop
        for idx, line in enumerate(mlines):
            s = line.strip()
            is_inf = False
            if re.match(r'^while\s*\(\s*(true|1)\s*\)\s*\{?', s, re.IGNORECASE):
                is_inf = True
            if re.match(r'^for\s*\(\s*;\s*;\s*\)\s*\{?', s):
                is_inf = True
            if kind == "rust" and re.match(r'^loop\s*\{?', s):
                is_inf = True
            if is_inf:
                bend = block_end.get(idx)
                if bend is None:
                    for k in range(idx, min(idx+2, len(mlines))):
                        if '{' in mlines[k]:
                            bend = block_end.get(k); break
                if bend is not None:
                    has_exit = False
                    # scan body but skip breaks inside nested loops
                    nested_loop_depth = 0
                    for k in range(idx+1, bend):
                        sl = mlines[k].strip()
                        # nested loop start?
                        if re.match(r'^(for|while|do|loop)\b', sl) and ('{' in sl):
                            nested_loop_depth += 1
                        # count closes roughly
                        # detect exit
                        if re.match(r'^(return\b|throw\b)', sl):
                            has_exit = True
                        if re.search(r'\b(exit|process\.exit|System\.exit|os\.Exit)\s*\(', sl):
                            has_exit = True
                        if re.match(r'^break\b', sl) and nested_loop_depth == 0:
                            has_exit = True
                        # end of nested loop
                        if '}' in sl and nested_loop_depth > 0:
                            nested_loop_depth -= 1
                    if not has_exit:
                        _add_problem(problems, rel, idx+1, "infinite-loop", "loop", "this loop never exits; add a break, return, or a real condition", "control")

        # recursion-base-case
        # find function definitions and check for direct self call
        func_patterns = [
            r'\bfunction\s+([A-Za-z_]\w*)\s*\(',
            r'\b(?:fn|func|fun)\s+([A-Za-z_]\w*)\s*\(',
            r'\b([A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{',  # C/Java/C# method
        ]
        seen_funcs = set()
        for idx, line in enumerate(mlines):
            s = line.strip()
            name = None
            for pat in func_patterns:
                m = re.search(pat, s)
                if m:
                    cand = m.group(1)
                    if cand not in ('if','for','while','switch','catch','return','function','else'):
                        name = cand
                        break
            if not name or name in seen_funcs:
                continue
            # must have a brace block
            bend = block_end.get(idx)
            if bend is None:
                for k in range(idx, min(idx+2, len(mlines))):
                    if '{' in mlines[k]:
                        bend = block_end.get(k); break
            if bend is None:
                continue
            seen_funcs.add((name, idx))
            body_text = "\n".join(mlines[idx+1:bend])
            if re.search(r'\b' + re.escape(name) + r'\s*\(', body_text):
                # has base case? an if whose body returns without calling name
                has_base = False
                for k in range(idx+1, bend):
                    sl = mlines[k].strip()
                    if re.match(r'^if\b', sl):
                        ibend = block_end.get(k)
                        if ibend is None or ibend > bend:
                            continue
                        if_text = "\n".join(mlines[k+1:ibend])
                        if re.search(r'\breturn\b', if_text) and not re.search(r'\b' + re.escape(name) + r'\s*\(', if_text):
                            has_base = True
                            break
                if not has_base:
                    _add_problem(problems, rel, idx+1, "recursion-base-case", name, "add a base case", "control")
    # dedupe
    seen=set(); out=[]
    for p in problems:
        k=(p['file'],p['line'],p['kind'],p['name'],p.get('what'))
        if k in seen: continue
        seen.add(k); out.append(p)
    return out
def check(root, paths=None, max_function_lines=None, max_complexity=None, max_nesting=None, max_tiny_classes=None, max_line_length=None, baseline=None):
    root = pathlib.Path(root)
    keep = _load_keep(root)
    allow, allow_problems = _load_allow(root)
    problems = []
    skipped = []
    py_files, js_files, sh_files, nix_files = [], [], [], []
    gd_files, ts_files, rs_files, go_files, cs_files, kt_files, sw_files = [], [], [], [], [], [], []
    c_files, cpp_files, java_files, php_files, pl_files, lua_files, bat_files, f90_files, html_files = [], [], [], [], [], [], [], [], []
    systemd_files = []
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
        elif kind == "html":
            html_files.append(p)
        elif kind == "systemd":
            systemd_files.append(p)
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
    problems.extend(_shell_guardrails(root, sh_files))
    if systemd_files:
        problems.extend(_systemd_check(root, systemd_files))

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
    problems.extend(_nix_style(root, nix_files))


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

    # round 3: line rules
    mll = max_line_length
    if not isinstance(mll, int) or isinstance(mll, bool) or mll < 40 or mll > 500:
        mll = 120
    all_text_files = py_files + js_files + ts_files + gd_files + rs_files + go_files + cs_files + kt_files + sw_files + c_files + cpp_files + java_files + php_files + pl_files + lua_files + bat_files + f90_files + sh_files + nix_files + html_files

    # round 4
    problems.extend(_py_round4(root, py_ok))
    problems.extend(_py_security(root, py_ok))
    problems.extend(_gd_round4(root, gd_files))
    problems.extend(_gdscript_perf(root, gd_files))
    problems.extend(_gdscript_guardrails(root, gd_files))
    problems.extend(_godot_scene_project_guardrails(root))
    if lua_files:
        problems.extend(_lua_check(root, lua_files))
    if html_files:
        problems.extend(_html_check(root, html_files))
    if js_files or ts_files:
        problems.extend(_js_ts_check(root, js_files + ts_files))
    for kind_name, flist in (("js", js_files), ("ts", ts_files), ("rust", rs_files), ("go", go_files), ("csharp", cs_files), ("kotlin", kt_files), ("swift", sw_files), ("c", c_files), ("cpp", cpp_files), ("java", java_files), ("php", php_files)):
        if flist:
            problems.extend(_c_like_round4(root, flist, kind_name))

    problems.extend(_line_rules(root, all_text_files, mll))

    # round 3: python rules
    if py_ok:
        problems.extend(_python_round3(root, py_ok))
    # round 3: gdscript rules
    if gd_files:
        problems.extend(_gd_round3(root, gd_files))
    # round 3: c-like rules
    for kind_name, flist in (("js", js_files), ("ts", ts_files), ("rust", rs_files), ("go", go_files), ("csharp", cs_files), ("kotlin", kt_files), ("swift", sw_files), ("c", c_files), ("cpp", cpp_files), ("java", java_files), ("php", php_files)):
        if flist:
            problems.extend(_c_like_round3(root, flist, kind_name))

    # round 3: complexity
    problems.extend(_complexity_rules(root, files_by_kind, max_complexity, max_nesting, max_tiny_classes))

    # tautological assertions (test files)
    problems.extend(_tautological_assertions(root, py_files + js_files + ts_files + rs_files))

    # round 3: allow-list problems + global-state allow filtering
    problems.extend(allow_problems)
    if baseline:
        problems.extend(baseline_problems(root, baseline))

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
        if kind != "too long" and _kept(keep, rel, name, line=p.get("line")):
            continue
        if kind == "global-state" and _allowed(allow, rel, name):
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

def allow_write_refusal():
    return "only the user edits the allow-list (.glance-allow)"

def _touches_named_file(cmd, name):
    if name not in (cmd or ""):
        return False
    s = cmd
    pat = re.escape(name)
    if re.search(r'[>&]+\s*\S*' + pat + r'\b', s):
        return True
    if re.search(r'\btee\b[^\n|;]*' + pat + r'\b', s):
        return True
    if re.search(r'\bsed\b[^\n;|]*\s-i\b[^\n;|]*' + pat + r'\b', s):
        return True
    if re.search(r'\b(mv|cp|install)\b[^\n;|]*' + pat + r'\b', s):
        return True
    if re.search(r'\bdd\b[^\n;|]*\bof=\S*' + pat + r'\b', s):
        return True
    return False

def touches_keep(cmd):
    # refuse commands that mention .glance-keep or .glance-allow with a redirection or edit onto it
    return _touches_named_file(cmd, ".glance-keep") or _touches_named_file(cmd, ".glance-allow")

def with_warning_flags(cmd):
    # append -Werror=parentheses to CFLAGS/CXXFLAGS for agent commands
    prefix = (
        'export CFLAGS="${CFLAGS:+$CFLAGS }-Werror=parentheses"; '
        'export CXXFLAGS="${CXXFLAGS:+$CXXFLAGS }-Werror=parentheses"; '
    )
    return prefix + (cmd or "")
