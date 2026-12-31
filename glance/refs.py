"""Which code file references which (imports, requires, includes), for the arrows on the map.

references(path) -> {"root", "edges": [[from, to], ...], "more"}: the project the path belongs to (the nearest folder
up from it with a project marker, else its own folder) and every reference between its files that resolves to a
real file. Languages: Nix (path literals: import ./x.nix, imports = [ ./a ], callPackage ../pkg {}), Lua (require
"a.b", dofile/loadfile), Python (import a.b, from .x import y), JavaScript/TypeScript (import/require/import()),
C/C++ (#include "x.h"), shell (source / . file), HTML (src= / href=). Each file's references are cached by its
modification time, so asking again is cheap.
"""
import os
import pathlib
import re

from glance import tools

MARKERS = (".git", "flake.nix", "package.json", "pyproject.toml", "setup.py", "Cargo.toml", "go.mod", "init.lua",
           "default.nix", "CMakeLists.txt", "Makefile")
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "target", "result", ".cache", "dist", "build", ".direnv"}
MAX_FILES, MAX_SIZE, MAX_EDGES = 3000, 512 * 1024, 4000
EXTS = {".nix": "nix", ".lua": "lua", ".py": "py", ".js": "js", ".mjs": "js", ".cjs": "js", ".jsx": "js", ".ts": "js",
        ".tsx": "js", ".c": "c", ".h": "c", ".cc": "c", ".cpp": "c", ".hpp": "c", ".sh": "sh", ".bash": "sh",
        ".html": "html", ".htm": "html"}


def _cache():
    try:
        return _cache.data
    except AttributeError:
        _cache.data = {}   # file -> (mtime_ns, [references as written])
        return _cache.data

NIX_PATH = re.compile(r"(?<![\w.$/-])(\.\.?/[\w./+-]+)")
LUA_REQ = re.compile(r"""\brequire\s*\(?\s*["']([\w./-]+)["']""")
LUA_FILE = re.compile(r"""\b(?:dofile|loadfile)\s*\(?\s*["']([\w./-]+)["']""")
PY_FROM = re.compile(r"^\s*from\s+(\.*[\w.]*)\s+import\s+([\w*, ()]+)", re.M)
PY_IMPORT = re.compile(r"^\s*import\s+([\w., ]+)", re.M)
JS_REF = re.compile(r"""(?:\bfrom\s*|\brequire\s*\(\s*|\bimport\s*\(\s*|^\s*import\s+)["']([^"'\n]+)["']""", re.M)
C_INC = re.compile(r'^\s*#\s*include\s+"([^"]+)"', re.M)
SH_SRC = re.compile(r"""^\s*(?:source|\.)\s+["']?([\w./${}-]+)["']?""", re.M)
HTML_REF = re.compile(r"""\b(?:src|href)\s*=\s*["']([^"'#?:]+)["']""", re.I)


def project_root(path):
    """The nearest folder up from `path` (itself if a folder) holding a project marker; else its own folder."""
    d = path if os.path.isdir(path) else os.path.dirname(path)
    home = os.path.expanduser("~")
    cur = d
    while True:
        if any(os.path.exists(os.path.join(cur, m)) for m in MARKERS):
            return cur
        up = os.path.dirname(cur)
        if up == cur or cur == home or cur == "/":
            return d
        cur = up


def code_files(root):
    out, stack = [], [root]
    room_left = MAX_FILES - len(out)
    while stack and room_left > 0:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if e.name not in SKIP_DIRS and not e.name.startswith("."):
                                stack.append(e.path)
                        elif e.is_file(follow_symlinks=False) and os.path.splitext(e.name)[1].lower() in EXTS:
                            out.append(e.path)
                    except OSError as e:
                        msg = f"[refs] walk entry error: {e}"
                        print(msg, flush=True)
        except OSError as e:
            msg = f"[refs] walk dir error: {e}"
            print(msg, flush=True)
        room_left = MAX_FILES - len(out)
    return out[:MAX_FILES]


def raw_refs(path):
    """The references a file makes, as written (cached by mtime)."""
    try:
        st = os.stat(path)
    except OSError:
        empty = []
        return empty
    cache = _cache()
    hit = cache.get(path)
    if hit and hit[0] == st.st_mtime_ns:
        return hit[1]
    refs = []
    if st.st_size <= MAX_SIZE and not tools.is_hidden(pathlib.Path(path)):
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            text = ""
        lang = EXTS.get(os.path.splitext(path)[1].lower())
        if lang == "nix":
            text = re.sub(r"(?m)#.*$", "", text)
            refs = [("path", m) for m in NIX_PATH.findall(text)]
        elif lang == "lua":
            text = re.sub(r"--.*$", "", text, flags=re.M)
            refs = [("lua", m) for m in LUA_REQ.findall(text)] + [("path", m) for m in LUA_FILE.findall(text)]
        elif lang == "py":
            for mod, names in PY_FROM.findall(text):
                refs.append(("py", mod))
                if set(mod) == {"."}:   # from . import a, b: each a module next to it
                    refs += [("py", mod + n.strip()) for n in names.strip("() ").split(",") if n.strip() and n.strip() != "*"]
            for mods in PY_IMPORT.findall(text):
                refs += [("py", m.strip().split(" ")[0]) for m in mods.split(",") if m.strip()]
        elif lang == "js":
            refs = [("js", m) for m in JS_REF.findall(text) if m.startswith(".") or m.startswith("/")]
        elif lang == "c":
            refs = [("path", m) for m in C_INC.findall(text)]
        elif lang == "sh":
            refs = [("path", m) for m in SH_SRC.findall(text) if "$" not in m]
        elif lang == "html":
            refs = [("path", m) for m in HTML_REF.findall(text) if not m.startswith("//")]
    if len(cache) > 20000:
        cache.clear()
    cache[path] = (st.st_mtime_ns, refs)
    return refs


def _file(p):
    return p if os.path.isfile(p) else None


def resolve(src, kind, ref, root):
    """The real file a reference points to, or None."""
    here = os.path.dirname(src)
    if kind == "path":
        p = os.path.normpath(os.path.join(root if ref.startswith("/") else here, ref.lstrip("/") if ref.startswith("/") else ref))
        if os.path.isdir(p):
            return _file(os.path.join(p, "default.nix")) or _file(os.path.join(p, "init.lua")) or _file(os.path.join(p, "index.html"))
        return _file(p)
    if kind == "lua":
        rel = ref.replace(".", "/")
        for base in (here, root, os.path.join(root, "lua"), os.path.join(root, "src")):
            hit = _file(os.path.join(base, rel + ".lua")) or _file(os.path.join(base, rel, "init.lua"))
            if hit:
                return hit
        return None
    if kind == "py":
        dots = len(ref) - len(ref.lstrip("."))
        mod = ref[dots:].replace(".", "/")
        bases = [here] if dots == 1 else [os.path.normpath(os.path.join(here, *[".."] * (dots - 1)))] if dots > 1 else [root, os.path.join(root, "src"), here]
        for base in bases:
            p = os.path.join(base, mod) if mod else base
            hit = _file(p + ".py") or _file(os.path.join(p, "__init__.py"))
            if hit:
                return hit
        return None
    if kind == "js":
        p = os.path.normpath(os.path.join(root if ref.startswith("/") else here, ref.lstrip("/") if ref.startswith("/") else ref))
        for cand in (p, p + ".js", p + ".ts", p + ".mjs", p + ".jsx", p + ".tsx", p + ".cjs",
                     os.path.join(p, "index.js"), os.path.join(p, "index.ts")):
            if os.path.isfile(cand):
                return cand
        return None
    return None


def references(path):
    path = os.path.normpath(path)
    if not path.startswith("/") or tools.is_hidden(pathlib.Path(path)):
        raise tools.ToolError("not a path on this PC")
    if not os.path.exists(path):
        raise tools.ToolError("%s does not exist" % path)
    root = project_root(path)
    if root in ("/", os.path.expanduser("~")):   # not one project: too much to read, and the arrows would be noise
        return {"root": root, "edges": [], "more": 0, "note": "pick a project folder or a file in one"}
    edges, seen = [], set()
    for f in code_files(root):
        for kind, ref in raw_refs(f):
            to = resolve(f, kind, ref, root)
            if to and to != f and (f, to) not in seen and (to == root or to.startswith(root + "/")):
                seen.add((f, to))
                edges.append([f, to])
    return {"root": root, "edges": edges[:MAX_EDGES], "more": max(0, len(edges) - MAX_EDGES)}
