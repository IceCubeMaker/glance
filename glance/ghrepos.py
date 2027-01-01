"""GitHub repos on glance's zoomable map: browse a repo's files and locate clones/references.

world.py lists repos at "@/github"; this module resolves a repo into a folder-like view (same shape as
fsview.list_dir) and indexes local folders to find where a repo is cloned or referenced.
"""

import json
import os
import pathlib
import re
import subprocess
import threading
import time

from glance import events, tools

TTL = 600
TIMEOUT = 15
GH_USER = None
_TREE_CACHE = {}
_LOCK = threading.Lock()
OWNER_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _safe_name(name, what):
    if not isinstance(name, str) or not name or not OWNER_RE.match(name) or name in (".", ".."):
        raise tools.ToolError("bad %s name: %r" % (what, name))
    return name


def _safe_sub(sub):
    if sub in ("", None):
        return ""
    if not isinstance(sub, str) or sub.startswith("/") or "\\" in sub:
        raise tools.ToolError("bad repo path: %r" % (sub,))
    parts = [p for p in sub.split("/") if p not in ("", ".")]
    if any(p == ".." for p in sub.split("/")):
        raise tools.ToolError("bad repo path: %r" % (sub,))
    return "/".join(parts)


def split_path(path):
    if not isinstance(path, str) or path == "@/github":
        return None
    prefix = "@/github/"
    if not path.startswith(prefix):
        return None
    rest = path[len(prefix):]
    if not rest:
        return None
    parts = rest.split("/", 1)
    repo = parts[0]
    if not repo:
        return None
    return (repo, parts[1] if len(parts) > 1 else "")


def _gh_user():
    global GH_USER
    if GH_USER is not None:
        return GH_USER
    try:
        r = subprocess.run(
            ["gh", "api", "user", "-q", ".login"],
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
        GH_USER = r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        GH_USER = ""
    return GH_USER


def _cache_path(owner, repo):
    return events.state_dir() / "github" / ("%s__%s.json" % (owner, repo))


def _load_disk(owner, repo):
    p = _cache_path(owner, repo)
    try:
        st = p.stat()
        if time.time() - st.st_mtime > TTL:
            return None
        return json.loads(p.read_text())
    except Exception as err:
        print(f"[ghrepos] cache read failed for {owner}/{repo}: {err}", flush=True)
        return None


def _save_disk(owner, repo, data):
    p = _cache_path(owner, repo)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(p)
    except Exception as err:
        print(f"[ghrepos] cache write failed for {owner}/{repo}: {err}", flush=True)


def _fetch_tree(owner, repo):
    key = (owner, repo)
    now = time.time()
    with _LOCK:
        cached = _TREE_CACHE.get(key)
        if cached and now - cached[0] < TTL:
            return cached[1]
    disk = _load_disk(owner, repo)
    if disk is not None:
        with _LOCK:
            _TREE_CACHE[key] = (now, disk)
        return disk
    r = subprocess.run(
        ["gh", "api", "repos/%s/%s/git/trees/HEAD?recursive=1" % (owner, repo)],
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
    )
    if r.returncode != 0:
        msg = (r.stderr or r.stdout or "gh api failed").strip()
        raise tools.ToolError("github tree %s/%s: %s" % (owner, repo, msg))
    try:
        data = json.loads(r.stdout or "{}")
    except ValueError as e:
        raise tools.ToolError("github tree %s/%s: bad json: %s" % (owner, repo, e))
    with _LOCK:
        _TREE_CACHE[key] = (time.time(), data)
    _save_disk(owner, repo, data)
    return data


def _direct_children(tree, sub):
    prefix = (sub + "/") if sub else ""
    blobs = {}
    dirs = {}
    seen = set()
    found_any = sub == ""
    for item in tree:
        path = item.get("path") or ""
        if sub and path == sub:
            found_any = True
        if prefix and not path.startswith(prefix):
            continue
        rel = path[len(prefix):] if prefix else path
        if not rel:
            found_any = True
            continue
        parts = rel.split("/")
        name = parts[0]
        if not name:
            continue
        found_any = True
        if len(parts) == 1:
            if item.get("type") == "tree":
                dirs.setdefault(name, {"used": 0, "n": 0})
            else:
                blobs[name] = blobs.get(name, 0) + int(item.get("size") or 0)
        else:
            d = dirs.setdefault(name, {"used": 0, "n": 0})
            if item.get("type") != "tree":
                d["used"] += int(item.get("size") or 0)
            key = (name, parts[1])
            if key not in seen:
                seen.add(key)
                d["n"] += 1
    if sub and not found_any:
        return None
    entries = []
    for name, size in blobs.items():
        if name in dirs:
            continue
        entries.append({"name": name, "size": size, "used": max(size, 4096)})
    for name, info in dirs.items():
        entries.append({"name": name, "dir": True, "used": max(info["used"], 4096), "n": info["n"]})
    entries.sort(key=lambda e: e["name"])
    return entries


def list_repo(owner, repo, sub=""):
    owner = _safe_name(owner, "owner")
    repo = _safe_name(repo, "repo")
    sub = _safe_sub(sub)
    data = _fetch_tree(owner, repo)
    entries = _direct_children(data.get("tree") or [], sub)
    if entries is None:
        raise tools.ToolError("no such repo path: %s/%s/%s" % (owner, repo, sub))
    base = "@/github/" + repo
    path = base + ("/" + sub if sub else "")
    if sub:
        parts = sub.split("/")
        parent = base + ("/" + "/".join(parts[:-1]) if len(parts) > 1 else "")
    else:
        parent = "@/github"
    out = {"path": path, "parent": parent, "entries": entries, "more": 0, "measuring": False}
    if data.get("truncated"):
        out["truncated"] = True
    return out


SKIP_NAMES = {"node_modules", ".cache", ".direnv"}
GITHUB_URL_RE = re.compile(
    r"(?:(?:https://github\.com/)|(?:ssh://git@github\.com/)|(?:git@github\.com:))"
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?(?=$|[^A-Za-z0-9_.-])"
)
FLAKE_GITHUB_RE = re.compile(r"github:(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)")


def _net_mounts():
    return tools.net_mounts()


def _is_net_mount(path, mounts):
    p = str(path)
    for m in mounts:
        if p == m or p.startswith(m.rstrip("/") + "/"):
            return True
    return False


def _skip_dir(name):
    return name in SKIP_NAMES or name.startswith("result")


def _read_text(path, limit=None):
    try:
        with open(path, "rb") as f:
            data = f.read(limit if limit is not None else -1)
        return data.decode(errors="replace")
    except Exception as err:
        print(f"[ghrepos] read failed for {path}: {err}", flush=True)
        return ""


def _parse_git_config(text):
    remotes = []
    current = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        m = re.match(r'^\[remote\s+"([^"]+)"\]\s*$', line)
        if m:
            current = m.group(1)
            continue
        if line.startswith("["):
            if not line.lower().startswith("[remote "):
                current = None
            continue
        if current and "=" in line:
            k, v = line.split("=", 1)
            if k.strip().lower() == "url":
                remotes.append((current, v.strip()))
    return remotes


def _follow_gitdir(git_path):
    p = pathlib.Path(git_path)
    if p.is_dir():
        return str(p / "config")
    try:
        content = p.read_text(errors="replace").strip()
    except Exception as err:
        print(f"[ghrepos] gitdir read failed for {git_path}: {err}", flush=True)
        return None
    m = re.match(r"gitdir:\s*(.+)$", content)
    if not m:
        return None
    gitdir = m.group(1).strip()
    gitdir = str((p.parent / gitdir).resolve()) if not os.path.isabs(gitdir) else str(pathlib.Path(gitdir).resolve())
    common = os.path.join(gitdir, "commondir")
    try:
        if os.path.isfile(common):
            rel = pathlib.Path(common).read_text().strip()
            common_dir = rel if os.path.isabs(rel) else str((pathlib.Path(gitdir) / rel).resolve())
            cfg = os.path.join(common_dir, "config")
            if os.path.isfile(cfg):
                return cfg
    except Exception as err:
        print(f"[ghrepos] commondir follow failed for {git_path}: {err}", flush=True)
    cfg = os.path.join(gitdir, "config")
    return cfg if os.path.isfile(cfg) else None


def _match_github_url(url):
    m = GITHUB_URL_RE.search(url or "")
    if not m:
        return None
    owner, repo = m.group("owner"), m.group("repo")
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not OWNER_RE.match(owner) or not OWNER_RE.match(repo):
        return None
    return (owner, repo)


def _add_repo(result, owner, repo, entry):
    key = "%s/%s" % (owner.lower(), repo.lower())
    bucket = result.setdefault(key, [])
    ident = (entry.get("path"), entry.get("kind"), entry.get("remote"), entry.get("how"))
    if ident not in {(e.get("path"), e.get("kind"), e.get("remote"), e.get("how")) for e in bucket}:
        bucket.append(entry)


def _scan_flake_lock(path, result):
    try:
        data = json.loads(pathlib.Path(path).read_text())
    except Exception as err:
        print(f"[ghrepos] flake.lock read failed for {path}: {err}", flush=True)
        return

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "github" and node.get("owner") and node.get("repo"):
                owner, repo = str(node["owner"]), str(node["repo"])
                if OWNER_RE.match(owner) and OWNER_RE.match(repo):
                    _add_repo(result, owner, repo, {"path": str(path), "kind": "reference", "how": "flake.lock"})
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)


def _scan_gitmodules(path, result):
    for raw_line in _read_text(path, 300000).splitlines():
        line = raw_line.strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip().lower() != "url":
            continue
        m = _match_github_url(v.strip())
        if m:
            _add_repo(result, m[0], m[1], {"path": str(path), "kind": "reference", "how": "submodule"})


def _scan_nix_text(path, text, result):
    for m in FLAKE_GITHUB_RE.finditer(text):
        owner, repo = m.group("owner"), m.group("repo")
        if OWNER_RE.match(owner) and OWNER_RE.match(repo):
            _add_repo(result, owner, repo, {"path": str(path), "kind": "reference", "how": "url"})
    for m in re.finditer(r"fetchFromGitHub\s*\{", text):
        block = text[m.end():m.end() + 300]
        owner_m = re.search(r'owner\s*=\s*"([A-Za-z0-9_.-]+)"', block)
        repo_m = re.search(r'repo\s*=\s*"([A-Za-z0-9_.-]+)"', block)
        if owner_m and repo_m:
            _add_repo(result, owner_m.group(1), repo_m.group(1),
                      {"path": str(path), "kind": "reference", "how": "fetchFromGitHub"})


def index(roots, max_depth=6):
    result = {}
    mounts = _net_mounts()
    folders = 0
    truncated = False

    def handle_file(path, name):
        try:
            os.lstat(path)
        except OSError as err:
            print(f"[ghrepos] stat failed for {path}: {err}", flush=True)
            return
        if not os.path.isfile(path) and not os.path.islink(path):
            return
        if name == "flake.lock":
            _scan_flake_lock(path, result)
        elif name == ".gitmodules":
            _scan_gitmodules(path, result)
        elif name == "flake.nix" or name.endswith(".nix"):
            try:
                size = os.path.getsize(path)
            except OSError as err:
                print(f"[ghrepos] size failed for {path}: {err}", flush=True)
                return
            if name != "flake.nix" and size > 300 * 1024:
                return
            _scan_nix_text(path, _read_text(path, 300 * 1024 + 1), result)

    for raw_root in roots or []:
        root = os.path.abspath(raw_root)
        if truncated:
            break
        stack = [(root, 0)]
        while stack:
            cur, depth = stack.pop()
            if folders >= 200000:
                truncated = True
                break
            if _is_net_mount(cur, mounts):
                continue
            try:
                with os.scandir(cur) as it:
                    entries = list(it)
            except OSError:
                continue
            folders += 1
            git_path = os.path.join(cur, ".git")
            if os.path.lexists(git_path):
                cfg = _follow_gitdir(git_path)
                if cfg:
                    for remote_name, url in _parse_git_config(_read_text(cfg)):
                        m = _match_github_url(url)
                        if m:
                            _add_repo(result, m[0], m[1], {"path": cur, "kind": "clone", "remote": remote_name})
            dirs = []
            for e in entries:
                name = e.name
                full = os.path.join(cur, name)
                try:
                    is_dir = e.is_dir(follow_symlinks=False)
                    is_file = e.is_file(follow_symlinks=False)
                except OSError:
                    continue
                if is_dir:
                    if name == ".git" or _skip_dir(name) or _is_net_mount(full, mounts):
                        continue
                    dirs.append(full)
                    continue
                interesting = name == "flake.lock" or name == ".gitmodules" or name == "flake.nix" or name.endswith(".nix")
                if not interesting:
                    continue
                if is_file or (os.path.isfile(full) and not _is_net_mount(full, mounts)):
                    handle_file(full, name)
            if depth < max_depth:
                for d in dirs:
                    stack.append((d, depth + 1))
    result["_stats"] = {"folders": folders, "truncated": truncated}
    return result


def where(owner, repo, index_result):
    if not index_result:
        return []
    key = "%s/%s" % ((owner or "").lower(), (repo or "").lower())
    items = index_result.get(key)
    if items is not None:
        return list(items)
    for k, v in index_result.items():
        if k != "_stats" and k.lower() == key:
            return list(v)
    return []


INDEX_TTL = 600
_BG = {"data": None, "t": 0.0, "running": False}
_BG_LOCK = threading.Lock()


def index_roots():
    return [os.path.expanduser("~"), "/etc/nixos", "/tmp"]


def _index_file():
    return events.state_dir() / "github" / "index.json"


def _rebuild():
    try:
        data = index(index_roots())
        f = _index_file()
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, f)
        with _BG_LOCK:
            _BG.update(data=data, t=time.time())
    finally:
        with _BG_LOCK:
            _BG["running"] = False


def where_cached(repo):
    with _BG_LOCK:
        if _BG["data"] is None:
            try:
                f = _index_file()
                _BG.update(data=json.loads(f.read_text()), t=f.stat().st_mtime)
            except (OSError, ValueError) as err:
                print(f"[ghrepos] index cache load failed: {err}", flush=True)
        stale = _BG["data"] is None or time.time() - _BG["t"] > INDEX_TTL
        if stale and not _BG["running"]:
            _BG["running"] = True
            threading.Thread(target=_rebuild, daemon=True, name="glance-gh-index").start()
        data, running = _BG["data"], _BG["running"]
    return where(_gh_user(), repo, data), running and data is None
