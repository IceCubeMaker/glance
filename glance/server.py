"""HTTP server: serves the web views, the event log (JSON + SSE) and the project file tree.

  glance-server [--port 47740] [--replay FIXTURE.jsonl [--speed 1.0] [--instant]]

Routes
  GET  /                      web/index.html (?snap=1&session=ID embeds the session so a headless
                              screenshot shows it without waiting for the stream)
  GET  /web/<file>            static files from web/
  GET  /api/theme             colours from ~/.config/theme/tui.json
  GET  /api/sessions          session list (newest first)
  GET  /api/events?session=ID&after=N
  GET  /api/stream?session=ID SSE: every event as `id: seq` / `data: json`, `: ping` every 15 s
  GET  /api/tree?session=ID   files under the session root with line counts (for the map)
  GET  /api/providers         providers and their models (no keys)
  POST /api/run               {root, provider, model?, models?, prompt} starts an agent session -> {session}
                              (models: [{provider, model}] in priority order, the next answers when one fails)
  POST /api/models            {session, models: [{provider, model}]} replaces an agent's models (priority order)
  POST /api/say               {session, text} continues a session whose turn has ended
  POST /api/stop              {session} interrupts the running turn
  POST /api/answer            {session, id, decision|answer} closes an open gate/ask
  (every POST needs the X-Glance: 1 header)
"""

import argparse
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

from glance import classify, events

HERE = pathlib.Path(__file__).resolve().parent.parent
WEB = HERE / "web"
THEME = pathlib.Path(os.path.expanduser("~/.config/theme/tui.json"))
DEFAULT_COLOURS = {
    "accent": "ffb4a2",
    "accent2": "e7bdb3",
    "bg": "1a110f",
    "border": "534340",
    "dim": "a08c88",
    "error": "f38ba8",
    "fg": "f1dfda",
    "info": "89dceb",
    "link": "dac58c",
    "ok": "a6e3a1",
    "onAccent": "140c0a",
    "panel": "231917",
    "peach": "fab387",
    "selection": "322825",
    "sub": "d8c2bd",
    "teal": "94e2d5",
    "warn": "f9e2af",
}
MAX_FILES = 4000
# build/cache output that git may not ignore in a fresh repo; it would crowd the map
JUNK = re.compile(
    r"(^|/)(__pycache__|node_modules|\.git|\.venv|\.mypy_cache|\.pytest_cache|result)(/|$)|\.(pyc|pyo|o|so)$"
)
TYPES = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".json": "application/json",
    ".png": "image/png",
    ".webmanifest": "application/manifest+json",
}

# Requests must name this server as Host (and Origin, when a browser sends one): blocks DNS rebinding,
# where a web page re-points its own hostname at 127.0.0.1 and drives the agent. GLANCE_HOSTS adds names
# (comma separated, host or host:port) for access through a proxy later.
EXTRA_HOSTS = {
    h.strip() for h in os.environ.get("GLANCE_HOSTS", "").split(",") if h.strip()
}


def host_ok(host, port):
    """Host header is this server: 127.0.0.1 / localhost / [::1] with our port, or a GLANCE_HOSTS entry."""
    if not host:
        return False
    if host.startswith("["):
        name, _, p = host.partition("]:")
        name += "]"
    elif ":" in host:
        name, _, p = host.rpartition(":")
    else:
        name, p = host, ""
    if host in EXTRA_HOSTS or name in EXTRA_HOSTS:
        return True
    return name in ("127.0.0.1", "localhost", "[::1]") and p == str(port)


def origin_ok(origin, port):
    if not origin:
        return True  # curl and other non-browser clients
    m = re.match(r"^https?://([^/]+)$", origin)
    return bool(m) and host_ok(m.group(1), port)


# hooks the agent loop registers: answer(session, event_id, payload) -> bool
answer_handlers = []


def theme():
    try:
        colours = json.loads(THEME.read_text()).get("colors", {})
    except (OSError, ValueError):
        colours = {}
    return dict(DEFAULT_COLOURS, **colours)


def file_tree(root):
    root = pathlib.Path(root)
    try:
        # tracked + untracked-but-not-ignored, so files the agent just created show up too
        names = (
            subprocess.run(
                ["git", "-C", str(root), "ls-files", "-co", "--exclude-standard", "-z"],
                capture_output=True,
                timeout=10,
                check=True,
            )
            .stdout.decode(errors="replace")
            .split("\0")
        )
        names = [n for n in names if n]
    except (OSError, subprocess.SubprocessError):
        names = []
    if not names:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [
                d
                for d in dirnames
                if not d.startswith(".") and d not in ("node_modules", "__pycache__")
            ]
            names += [
                os.path.relpath(os.path.join(dirpath, f), root) for f in filenames
            ]
            if len(names) > MAX_FILES:
                break
    out = []
    for name in names[:MAX_FILES]:
        if not name or JUNK.search(name):
            continue
        p = root / name
        try:
            size = p.stat().st_size
            if size > 2_000_000:
                lines = size // 50
            else:
                data = p.read_bytes()
                lines = (
                    data.count(b"\n") + 1
                    if b"\0" not in data[:1024]
                    else max(1, size // 50)
                )
        except OSError:
            continue
        out.append({"path": name, "lines": lines})
    return out


def session_root(s):
    root = s.meta.get("root")
    return root if root and os.path.isdir(root) else None


class Handler(BaseHTTPRequestHandler):
    server_version = "glance"

    def log_message(self, fmt, *args):
        if os.environ.get("GLANCE_DEBUG"):
            sys.stderr.write("%s\n" % (fmt % args))

    def send(self, code, body, ctype="application/json"):
        if not isinstance(body, bytes):
            body = (json.dumps(body) if ctype == "application/json" else body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def guard(self):
        port = self.server.server_address[1]
        if not host_ok(self.headers.get("Host"), port) or not origin_ok(
            self.headers.get("Origin"), port
        ):
            self.send(403, {"error": "wrong Host/Origin"})
            return False
        return True

    def do_GET(self):
        if not self.guard():
            return
        try:
            self.get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (
            Exception
        ) as e:  # a bad request must get an answer, not a dropped connection
            self.send(500, {"error": type(e).__name__})

    def do_POST(self):
        if not self.guard():
            return
        try:
            self.post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self.send(500, {"error": type(e).__name__})

    def get(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        path = url.path
        if path == "/":
            return self.index(q)
        if path.startswith("/web/"):
            f = (WEB / path[5:]).resolve()
            if f.parent != WEB.resolve() or not f.is_file():
                return self.send(404, {"error": "not found"})
            return self.send(
                200, f.read_bytes(), TYPES.get(f.suffix, "application/octet-stream")
            )
        if path == "/api/describe":
            from glance import deadcode as dc
            p = q.get("path") or "."
            pp = pathlib.Path(p)
            if pp.is_dir():
                files = [fp for fp in dc._iter_files(pp) if fp.suffix.lower() not in {".md", ".markdown"}]
                files = sorted(files)[:300]
                items = []
                for fp in files:
                    status, text, _ = dc.parse_file_header(fp)
                    items.append({"path": str(fp), "status": status, "text": text})
                return self.send(200, {"items": items})
            else:
                status, text, _ = dc.parse_file_header(pp)
                return self.send(200, {"path": str(pp), "status": status, "text": text})
        if path == "/api/theme":
            return self.send(200, theme())
        if path == "/api/sessions":
            return self.send(200, events.list_sessions())
        if path == "/api/providers":
            from glance import providers

            return self.send(200, providers.public_list())
        if path == "/api/provider-models":
            from glance import providers
            name = q.get("name") or ""
            try:
                models = providers.fetch_models(name)
            except Exception as e:
                return self.send(400, {"error": str(e)})
            return self.send(200, {"name": name, "models": models})
        if path == "/api/file":
            p = pathlib.Path(q.get("path") or "").expanduser()
            if not str(p):
                return self.send(400, {"error": "missing path"})
            try:
                p = p.resolve()
            except Exception:
                return self.send(400, {"error": "bad path"})
            if not p.exists() or not p.is_file():
                return self.send(404, {"error": "file not found"})
            if p.stat().st_size > 2_000_000:
                return self.send(400, {"error": "file too large"})
            try:
                text = p.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                return self.send(400, {"error": "not a text file"})
            return self.send(200, {"path": str(p), "text": text})
        if path == "/api/org":
            from glance import agent, org

            agents = {}
            for sid, r in agent.runners.items():
                s = r.session
                if s.meta.get("closed"):
                    continue
                agents[sid] = {
                    "title": s.meta.get("title") or sid,
                    "provider": s.meta.get("provider"),
                    "model": s.meta.get("model"),
                    "colour": s.meta.get("colour"),
                    "busy": r.busy,
                }
            return self.send(
                200,
                {
                    "org": org.snapshot(),
                    "agents": agents,
                    "permissions": org.PERMISSION_TEXT,
                },
            )
        if path == "/api/fs":
            return self.fs(q)
        if path == "/api/info":
            return self.send(200, {"home": os.path.expanduser("~")})
        if path in (
            "/api/preview",
            "/api/raw",
            "/api/thumb",
        ):  # a file's contents for a tile zoomed in far enough
            return self.preview(path[5:], q.get("path") or "")
        if (
            path == "/api/where"
        ):  # where one of the user's GitHub repos is cloned or referenced
            from glance import ghrepos

            places, indexing = ghrepos.where_cached(q.get("repo") or "")
            return self.send(200, {"places": places, "indexing": indexing})
        if path == "/api/overview":
            return self.send(200, overview())
        if (
            path == "/api/refs"
        ):  # which code file references which, in the project of a file or folder (refs.py)
            return self.refs(q.get("path") or "")
        if path == "/api/dirs":
            return self.dirs(q)
        if path == "/api/checkroot":
            from glance import tools

            try:
                return self.send(
                    200,
                    {"ok": True, "path": str(tools.check_root(q.get("path") or ""))},
                )
            except tools.ToolError as e:
                return self.send(200, {"ok": False, "error": str(e)})
        s = events.get(q.get("session"))
        if path.startswith("/api/") and s is None:
            return self.send(404, {"error": "unknown session"})
        if path == "/api/deadcode":
            from glance import deadcode, org
            try:
                proj = org.project_of(s.id)
            except Exception:
                proj = None
            root = deadcode.project_root(proj, session_root(s))
            if not root:
                return self.send(200, {"problems": [], "skipped": ["no project root"]})
            return self.send(200, deadcode.check(root))
        if path == "/api/events":
            after = q.get("after", "0")
            if not after.isdigit():
                return self.send(400, {"error": "after must be a number"})
            return self.send(200, s.events[int(after) :])
        if path == "/api/seen":  # a screenshot an agent looked at (tools.screenshot)
            from glance import tools

            name = q.get("name") or ""
            f = s.dir / "seen" / name
            if not tools.SEEN_NAME.match(name) or not f.is_file():
                return self.send(404, {"error": "no such picture"})
            return self.send_file(f.read_bytes(), "image/png")
        if path == "/api/tree":
            root = session_root(s)
            return self.send(
                200, {"root": root, "files": file_tree(root) if root else []}
            )
        if path == "/api/stream":
            after = self.headers.get("Last-Event-ID") or q.get("after", "0")
            if not after.isdigit():
                return self.send(400, {"error": "after must be a number"})
            return self.stream(s, int(after))
        self.send(404, {"error": "not found"})

    def send_file(self, data, ctype):
        """Bytes of a user file for the map: never run as a page of glance's origin (sandboxed, no sniffing)."""
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def refs(self, p):
        from glance import refs, tools

        box = {}

        def work():
            try:
                box["ok"] = refs.references(p)
            except tools.ToolError as e:
                box["err"] = (403, str(e))
            except (OSError, ValueError) as e:
                box["err"] = (400, str(e))

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(15)
        if t.is_alive():
            return self.send(504, {"error": "reading the project took too long"})
        if "err" in box:
            return self.send(box["err"][0], {"error": box["err"][1]})
        return self.send(200, box["ok"])

    def preview(self, what, p):
        from glance import preview, tools

        if not p.startswith("/"):
            return self.send(
                404, {"error": "only files on this PC can be shown so far"}
            )
        box = {}

        def work():
            try:
                real = preview.check(p)
                kind = preview.kind_of(real)
                if what == "preview":
                    if kind == "text":
                        d = preview.text_preview(real)
                        d["marks"] = preview.marks(p, _write_events())
                    else:
                        d = {
                            "kind": kind,
                            "raw": preview.raw_ok(real),
                            "thumb": kind
                            in ("svg", "pdf", "video", "audio", "font", "office"),
                        }
                    box["ok"] = ("json", d)
                elif what == "raw":
                    if not preview.raw_ok(real) or os.path.getsize(real) > RAW_MAX:
                        raise tools.ToolError("not shown directly")
                    with open(real, "rb") as f:
                        box["ok"] = (
                            "bytes",
                            f.read(),
                            RAW_TYPES.get(
                                os.path.splitext(real)[1].lower(),
                                "application/octet-stream",
                            ),
                        )
                else:
                    box["ok"] = (
                        "bytes",
                        pathlib.Path(preview.thumbnail(real)).read_bytes(),
                        "image/png",
                    )
            except tools.ToolError as e:
                box["err"] = (403, str(e))
            except OSError as e:
                box["err"] = (404, str(e.strerror or e))
            except ValueError as e:  # e.g. a NUL in the path
                box["err"] = (400, str(e))
            except Exception as e:  # a preview bug must still answer the request
                box["err"] = (500, "%s: %s" % (type(e).__name__, e))

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(6 if what != "thumb" else 70)
        if t.is_alive():
            return self.send(504, {"error": "took too long"})
        if "err" in box:
            return self.send(box["err"][0], {"error": box["err"][1]})
        if box["ok"][0] == "json":
            return self.send(200, box["ok"][1])
        return self.send_file(box["ok"][1], box["ok"][2])

    def fs(self, q):
        """One folder of the whole-PC map; 6 s limit so a stale mount answers with an error, never a hang."""
        from glance import fsview, ghrepos, remote, tools, world

        box = {}

        def work():
            try:
                want = set(filter(None, (q.get("want") or "").split("/")))
                p = q.get("path") or "/"
                srv, gh = remote.split_path(p), ghrepos.split_path(p)
                if (
                    gh
                ):  # a GitHub repo of the gh login: its files from the git trees API
                    box["ok"] = ghrepos.list_repo(ghrepos._gh_user(), gh[0], gh[1])
                elif srv:  # a folder on a server: listed over ssh (never through the sshfs mounts)
                    host = world.server_host(srv[0])
                    if not host:
                        raise tools.ToolError(
                            "%s is offline or does not answer over ssh" % srv[0]
                        )
                    box["ok"] = dict(
                        remote.list_dir(host, srv[1], want, timeout=5), path=p
                    )
                elif p == "@" or p.startswith(
                    "@/"
                ):  # the world above This PC: servers, devices, GitHub
                    box["ok"] = world.list_world(p)
                else:
                    box["ok"] = fsview.list_dir(p, want)
            except tools.ToolError as e:
                box["err"] = (403, str(e))
            except remote.RemoteError as e:
                box["err"] = (e.code, str(e))
            except PermissionError:
                box["err"] = (403, "no permission")
            except OSError as e:
                box["err"] = (404, str(e.strerror or e))

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(6)
        if t.is_alive():
            return self.send(
                504, {"error": "did not answer (an offline network mount?)"}
            )
        if "err" in box:
            return self.send(box["err"][0], {"error": box["err"][1]})
        self.send(200, box["ok"])

    def dirs(self, q):
        """Sub-folders of a folder, for the project picker. Protected folders never show; dot-folders only
        with hidden=1. Network mounts are listed but never probed, and a folder that does not answer within
        4 s (a stale mount) gives an error instead of hanging the dialog."""
        from glance import tools

        home = pathlib.Path(os.path.expanduser("~"))
        d = pathlib.Path(
            os.path.abspath(os.path.expanduser(q.get("path") or str(home)))
        )
        show_hidden = q.get("hidden") == "1"
        mounts = tools.net_mounts()
        box = {}

        def work():
            try:
                rd = d.resolve()
                if not rd.is_dir():
                    box["err"] = (404, "not a folder: %s" % d)
                    return
                if tools.is_hidden(rd):
                    box["err"] = (403, "protected folder")
                    return
                entries = []
                with os.scandir(rd) as it:
                    for e in it:
                        if e.name.startswith(".") and not show_hidden:
                            continue
                        if e.path in mounts:
                            entries.append({"name": e.name, "net": True})
                            continue
                        if not e.is_dir(follow_symlinks=True):
                            continue
                        full = pathlib.Path(e.path).resolve()
                        if tools.is_hidden(full) or str(full) in mounts:
                            continue
                        entries.append(
                            {
                                "name": e.name,
                                "git": os.path.exists(os.path.join(e.path, ".git")),
                            }
                        )
                box["ok"] = (rd, entries)
            except PermissionError:
                box["err"] = (403, "no permission to read %s" % d)
            except OSError as e:
                box["err"] = (500, "cannot read %s: %s" % (d, e.strerror or e))

        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(4)
        if t.is_alive():
            return self.send(
                504,
                {"error": "%s did not answer (a network mount that is offline?)" % d},
            )
        if "err" in box:
            return self.send(box["err"][0], {"error": box["err"][1]})
        rd, entries = box["ok"]
        entries.sort(key=lambda x: x["name"].lower())
        shortcuts = [{"label": "Home", "path": str(home)}]
        for name in ("Projects", "projects", "src", "code"):
            if str(home / name) not in mounts and (home / name).is_dir():
                shortcuts.append({"label": name, "path": str(home / name)})
        shortcuts.append({"label": "/tmp", "path": "/tmp"})
        self.send(
            200,
            {
                "path": str(rd),
                "parent": str(rd.parent) if rd != rd.parent else None,
                "entries": entries[:2000],
                "more": len(entries) > 2000,
                "shortcuts": shortcuts,
            },
        )

    def index(self, q):
        page = (WEB / "index.html").read_text()
        s = events.get(q.get("session")) if q.get("snap") else None
        if s is not None:
            root = session_root(s)
            boot = {
                "session": s.meta,
                "events": s.events,
                "tree": {"root": root, "files": file_tree(root) if root else []},
                "theme": theme(),
                "snap": True,
            }
            # </ must not end the script element early
            # neither </script> nor <!-- may appear inside the script element
            data = json.dumps(boot).replace("</", "<\\/").replace("<!--", "<\\u0021--")
            page = page.replace(
                "<!--BOOT-->", "<script>window.GLANCE_BOOT=%s</script>" % data
            )
        self.send(200, page, "text/html")

    def stream(self, s, after):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        seq = after
        try:
            while True:
                new = s.since(seq, timeout=15)
                if not new:
                    self.wfile.write(b": ping\n\n")
                for ev in new:
                    self.wfile.write(
                        ("id: %d\ndata: %s\n\n" % (ev["seq"], json.dumps(ev))).encode()
                    )
                    seq = ev["seq"]
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def post(self):
        if self.headers.get("X-Glance") != "1":
            return self.send(403, {"error": "missing X-Glance header"})
        n = self.headers.get("Content-Length") or "0"
        if not n.isdigit() or int(n) > 1_000_000:
            return self.send(400, {"error": "bad Content-Length"})
        try:
            body = json.loads(self.rfile.read(int(n)) or b"{}")
        except ValueError:
            return self.send(400, {"error": "bad json"})
        if not isinstance(body, dict):
            return self.send(400, {"error": "body must be a JSON object"})
        if any(
            body.get(k) is not None and not isinstance(body[k], str)
            for k in ("session", "id")
        ):
            return self.send(400, {"error": "session and id must be text"})
        path = urlparse(self.path).path
        if path == "/api/run":
            return self.run(body)
        if path in ("/api/say", "/api/stop"):
            return self.say(path, body)
        if path == "/api/grants":
            from glance import agent

            try:
                return self.send(
                    200,
                    {
                        "grants": agent.set_grants(
                            body.get("session"), body.get("grants")
                        )
                    },
                )
            except ValueError as e:
                return self.send(409, {"error": str(e)})
        if path == "/api/models":
            from glance import agent

            try:
                models = agent.set_models(body.get("session"), body.get("models"))
                return self.send(200, {"models": models})
            except ValueError as e:
                return self.send(409, {"error": str(e)})
        if (
            path == "/api/deadline"
        ):  # work only so long: {session, minutes (0 = no limit), add}
            from glance import agent

            try:
                return self.send(
                    200,
                    {
                        "deadline": agent.set_deadline(
                            body.get("session"),
                            body.get("minutes"),
                            body.get("add") is True,
                        )
                    },
                )
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if (
            path == "/api/gates"
        ):  # checks every task of an agent must pass: {session, gates: [commands]}
            from glance import agent

            try:
                return self.send(
                    200,
                    {"gates": agent.set_gates(body.get("session"), body.get("gates"))},
                )
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if (
            path == "/api/repos"
        ):  # what an agent may do on a GitHub repo: {session, repo: owner/name, perms: {push, force, prs, issues}}
            from glance import agent

            try:
                return self.send(
                    200,
                    {
                        "repos": agent.set_repos(
                            body.get("session"), body.get("repo"), body.get("perms")
                        )
                    },
                )
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if (
            path == "/api/cantask"
        ):  # which agents this one may give tasks to: {session, to: [ids]}
            from glance import agent

            try:
                return self.send(
                    200,
                    {
                        "can_task": agent.set_can_task(
                            body.get("session"), body.get("to")
                        )
                    },
                )
            except ValueError as e:
                return self.send(400, {"error": str(e)})

        if path == "/api/file":
            p = pathlib.Path((body.get("path") or "")).expanduser()
            text = body.get("text")
            if not str(p):
                return self.send(400, {"error": "missing path"})
            if not isinstance(text, str):
                return self.send(400, {"error": "text must be a string"})
            try:
                p = p.resolve()
            except Exception:
                return self.send(400, {"error": "bad path"})
            allowed = [pathlib.Path.home().resolve(), pathlib.Path("/tmp").resolve(), pathlib.Path("/etc/nixos").resolve()]
            if not any(str(p) == str(a) or str(p).startswith(str(a) + os.sep) for a in allowed):
                return self.send(403, {"error": "path not allowed"})
            if p.exists() and not p.is_file():
                return self.send(400, {"error": "not a file"})
            if len(text.encode("utf-8")) > 2_000_000:
                return self.send(400, {"error": "file too large"})
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
            return self.send(200, {"ok": True, "path": str(p)})
        if (
            path == "/api/group"
        ):  # which group an agent is listed under in the agents bar
            from glance import agent

            try:
                return self.send(
                    200,
                    {"group": agent.set_group(body.get("session"), body.get("group"))},
                )
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if path == "/api/deadgate":
            from glance import agent
            sid = body.get("session")
            on = body.get("on")
            r = agent.runners.get(sid)
            if r:
                r.session.meta["dead_code_gate"] = bool(on)
                r.session.save_meta()
                return self.send(200, {"ok": True, "dead_code_gate": r.session.meta["dead_code_gate"]})
            meta_path = events.state_dir() / "sessions" / (sid or "") / "meta.json"
            if not meta_path.exists():
                return self.send(404, {"error": "no such session"})
            meta = json.loads(meta_path.read_text())
            meta["dead_code_gate"] = bool(on)
            tmp = meta_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(meta, indent=1))
            tmp.replace(meta_path)
            return self.send(200, {"ok": True, "dead_code_gate": meta["dead_code_gate"]})
        if path == "/api/agent":
            from glance import agent

            try:
                return self.send(
                    200,
                    agent.set_brief(
                        body.get("session"),
                        body.get("identity"),
                        body.get("tasks"),
                        body.get("title"),
                        body.get("no_questions"),
                    ),
                )
            except ValueError as e:
                return self.send(409, {"error": str(e)})
        if path == "/api/triggers":
            from glance import agent

            try:
                return self.send(
                    200,
                    {
                        "triggers": agent.set_triggers(
                            body.get("session"), body.get("triggers")
                        )
                    },
                )
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if path == "/api/commands":
            from glance import agent

            try:
                return self.send(
                    200,
                    {
                        "commands": agent.set_commands(
                            body.get("session"),
                            body.get("program"),
                            body.get("mode"),
                            body.get("default"),
                        )
                    },
                )
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if path == "/api/org":
            from glance import agent, org, tools

            op = body.get("op")
            args = body.get("args") or {}
            if not isinstance(op, str) or not op:
                return self.send(400, {"error": "op is required"})
            if op == "add_agent":
                aid = args.get("agent_id")
                s = agent.events.get(aid)
                if s is None or s.meta.get("closed"):
                    return self.send(400, {"error": "no such session: %s" % aid})
            if op == "draft_description":
                from glance import providers as prov
                pid = (args or {}).get("project_id")
                project = (org.load().get("projects") or {}).get(pid)
                if not project or not (project.get("root") or "").strip():
                    return self.send(400, {"error": "no such project or project root not set"})
                root = project["root"]
                provider = (args or {}).get("provider") or "openai"
                model = (args or {}).get("model") or "gpt-4.1-mini"
                entries = prov.clean_entries([{"provider": provider, "model": model}])
                chain = prov.chain(entries)
                s = events.create({"root": root, "provider": entries[0]["provider"], "model": entries[0]["model"], "models": entries, "title": "draft description"})
                s.meta["alone"] = True
                s.meta["draft_project"] = pid
                s.meta["grants"] = [{"path": root, "mode": "ro"}]
                s.save_meta()
                r = agent.runner_class(chain)(s, chain[0], root, chain=chain)
                agent.runners[s.id] = r
                prompt = (
                    "Read this project and write a goals-style description covering every existing feature. "
                    "Be concrete and complete. When ready, call submit_draft with the full description text."
                )
                def run_draft(sid=s.id):
                    rr = agent.runners.get(sid)
                    try:
                        if rr:
                            rr.say(prompt)
                            # wait for completion
                            for _ in range(600):
                                if not rr.busy:
                                    break
                                time.sleep(0.1)
                    finally:
                        try:
                            agent.close(sid)
                        except Exception:
                            pass
                        try:
                            agent.runners.pop(sid, None)
                            shutil.rmtree(events.SESSIONS / sid, ignore_errors=True)
                        except Exception:
                            pass
                threading.Thread(target=run_draft, daemon=True).start()
                return self.send(200, {"ok": True, "session": s.id, "project": pid})
            whitelist = {
                "create_role": org.create_role,
                "update_role": org.update_role,
                "delete_role": org.delete_role,
                "create_project": org.create_project,
                "update_project": org.update_project,
                "delete_project": org.delete_project,
                "create_desk": org.create_desk,
                "rename_desk": org.rename_desk,
                "update_desk": org.update_desk,
                "delete_desk": org.delete_desk,
                "create_seat": org.create_seat,
                "delete_seat": org.delete_seat,
                "add_agent": org.add_agent,
                "remove_agent": org.remove_agent,
                "grant_role": org.grant_role,
                "revoke_role": org.revoke_role,
                "sit": org.sit,
                "stand": org.stand,
                "set_keep_memory": org.set_keep_memory,
                "set_duty": org.set_duty,
                "create_task": org.create_task,
                "update_task": org.update_task,
                "delete_task": org.delete_task,
                "run_project_tests": org.run_project_tests,
                "approve_task": org.approve_task,
                "reject_task": org.reject_task,
                "request_change": org.request_change,
                "suggest_description": org.suggest_description,
                "decide_suggestion": org.decide_suggestion,
                "answer": org.answer,
                "duplicate": agent.duplicate,
            }
            if op in ("create_project", "update_project") and args.get("root"):
                try:
                    args["root"] = str(tools.check_root(args["root"]))
                except tools.ToolError as e:
                    return self.send(400, {"error": str(e)})
            fn = whitelist.get(op)
            if fn is None:
                return self.send(400, {"error": "unknown op %s" % op})
            try:
                result = fn(**args)
            except TypeError as e:
                return self.send(400, {"error": str(e)})
            except (org.OrgError, ValueError) as e:
                return self.send(400, {"error": str(e)})
            if op in ("sit", "stand", "grant_role", "revoke_role", "remove_agent"):
                aid = args.get("agent_id")
                if aid:
                    try:
                        agent.apply_seat(aid)
                    except ValueError as e:
                        return self.send(400, {"error": str(e)})
            if op in ("create_task", "sit", "set_duty"):
                threading.Thread(target=agent.dispatch, daemon=True).start()
            return self.send(200, {"ok": True, "result": result, "org": org.snapshot()})
        if path == "/api/schedules":
            from glance import agent

            try:
                return self.send(
                    200,
                    {
                        "schedules": agent.set_schedules(
                            body.get("session"), body.get("schedules")
                        )
                    },
                )
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if path == "/api/review":
            from glance import agent

            try:
                return self.send(
                    200,
                    agent.review(
                        body.get("session"),
                        body.get("number"),
                        body.get("accept"),
                        body.get("feedback") or "",
                        body.get("check"),
                    ),
                )
            except ValueError as e:
                return self.send(409, {"error": str(e)})
        if path == "/api/fsop":
            from glance import fileops

            op = body.get("op")
            try:
                from glance import fsview

                fsview.forget(body.get("path") or "")
                if op in ("mkdir", "touch"):
                    return self.send(
                        200,
                        {
                            "path": fileops.create(
                                body.get("path") or "", body.get("name"), op == "mkdir"
                            )
                        },
                    )
                if op == "trash":
                    return self.send(
                        200, {"trashed": fileops.trash(body.get("path") or "")}
                    )
            except fileops.OpError as e:
                return self.send(409, {"error": str(e)})
            return self.send(400, {"error": "op must be mkdir, touch or trash"})
        if path == "/api/close":
            from glance import agent

            if agent.close(body.get("session")):
                return self.send(200, {"ok": True})
            return self.send(409, {"error": "no running agent with that id"})
        if path != "/api/answer":
            return self.send(404, {"error": "not found"})
        s = events.get(body.get("session"))
        if s is None:
            return self.send(404, {"error": "unknown session"})
        opened = {e.get("id"): e for e in s.open_events()}
        ev = opened.get(body.get("id"))
        if ev is None or ev["kind"] not in ("gate", "ask"):
            return self.send(409, {"error": "nothing open with that id"})
        if ev["kind"] == "gate" and body.get("decision") not in ("approve", "deny"):
            return self.send(400, {"error": "decision must be approve or deny"})
        if ev["kind"] == "ask" and not (
            isinstance(body.get("answer"), str) and body["answer"].strip()
        ):
            return self.send(400, {"error": "answer must be a non-empty string"})
        if (
            (ev.get("data") or {}).get("request") == "access"
            and body.get("decision") == "approve"
            and body.get("mode") not in ("ro", "rw")
        ):
            return self.send(400, {"error": "mode must be ro or rw"})
        for h in answer_handlers:
            try:
                if h(s, ev, body):
                    return self.send(200, {"ok": True})
            except (
                ValueError
            ) as e:  # the access cannot be given (any more); the request stays open
                return self.send(409, {"error": str(e)})
        # nobody is waiting on it (replay / dead loop): just close it in the log
        data = (
            {"decision": body.get("decision")}
            if ev["kind"] == "gate"
            else {"answer": body.get("answer")}
        )
        s.emit(ev["kind"], "end", agent=ev.get("agent", "main"), id=ev["id"], data=data)
        self.send(200, {"ok": True})

    def run(self, body):
        from glance import agent, providers

        models = body.get("models") if isinstance(body.get("models"), list) and body.get("models") else None
        prov = body.get("provider")
        if models and isinstance(models[0], dict) and not prov:
            prov = models[0].get("provider")
        root, prompt, title = (
            body.get(k)
            if isinstance(body.get(k), str) and body.get(k).strip()
            else None
            for k in ("root", "prompt", "title")
        )
        if not isinstance(prov, str) or not prov.strip():
            return self.send(400, {"error": "provider is required"})
        if prompt and not root:
            return self.send(
                400,
                {
                    "error": "a task needs access first: create the agent, grant it files, then send the task"
                },
            )
        model = (
            body.get("model")
            if isinstance(body.get("model"), str) and body.get("model")
            else None
        )
        try:
            s = agent.start(
                root,
                prov,
                model,
                prompt,
                title,
                body.get("identity") if isinstance(body.get("identity"), str) else None,
                models=models,
            )
        except (ValueError, providers.ProviderError) as e:
            return self.send(400, {"error": str(e)})
        self.send(200, {"session": s.id})

    def say(self, path, body):
        from glance import agent

        r = agent.runner_for(body.get("session"))
        if r is None:
            return self.send(409, {"error": "this agent was deleted"})
        if path == "/api/stop":
            r.stop()
            return self.send(200, {"ok": True})
        text = body.get("text")
        if not isinstance(text, str) or not text.strip():
            return self.send(400, {"error": "text is required"})
        ok = r.say(text, free=body.get("free") is True)
        if ok is not True:
            return self.send(409, {"error": ok})
        self.send(200, {"ok": True})


PATH_KINDS = {"explore", "write"}
THINK_AFTER = 8  # seconds of waiting for the model after which the agent is drawn thinking, not doing its last action
_overview_cache = {}


def _abs(target, root):
    if (
        not target
        or not isinstance(target, str)
        or any(c.isspace() for c in target)
        or "://" in target
    ):
        return None
    p = target if target.startswith("/") else os.path.join(root or "/", target)
    return os.path.normpath(p)


COMMAND_KINDS = {"run", "rebuild", "download", "test", "commit"}
_which_cache = {}


def _record(evs, meta):
    """How far its work can be trusted (after Lauren Tan's revert rate): tasks you accepted and sent back, and how
    often its checks (each task's own and the ones for every task) passed when they ran."""
    accepted = sent_back = 0
    for e in evs:
        rv = (e.get("data") or {}).get("review") if e.get("kind") == "tasks" else None
        if rv:
            accepted += bool(rv.get("accepted"))
            sent_back += not rv.get("accepted")
    checks = {t["check"] for t in meta.get("tasks") or [] if t.get("check")} | set(
        meta.get("gates") or []
    )
    ends = {e.get("id"): e for e in evs if e.get("phase") == "end"}
    runs = [
        ends[e["id"]].get("exit") == 0
        for e in evs
        if e.get("phase") == "start"
        and e.get("target") in checks
        and e.get("id") in ends
    ]
    return {
        "accepted": accepted,
        "sent_back": sent_back,
        "checks_passed": sum(runs),
        "checks_run": len(runs),
    }


def _which(name):
    """Where a program is (the PATH entry, links not followed: /run/current-system/sw/bin/git reads better than its
    store path), or None."""
    if name not in _which_cache:
        if len(_which_cache) > 500:
            _which_cache.clear()
        _which_cache[name] = shutil.which(name)
    return _which_cache[name]


def _dest(src, dst, many, root):
    """Where a moved/copied file ended up: inside `dst` when that is a folder holding it now, else `dst` itself."""
    to = _abs(dst, root)
    if not to or not src or any(c in src for c in "*?["):
        return to
    inner = os.path.join(to, os.path.basename(os.path.normpath(src)))
    return inner if many or (os.path.isdir(to) and os.path.lexists(inner)) else to


def _in_grants(path, grants):
    """Whether the most specific grant covering `path` gives access (a deeper "none" carves it out)."""
    best, mode = None, None
    for g in grants or []:
        gp = (g.get("path") or "").rstrip("/") or "/"
        if path == gp or gp == "/" or path.startswith(gp + "/"):
            if best is None or len(gp) > len(best):
                best, mode = gp, g.get("mode")
    return best is not None and mode != "none"


RAW_MAX = 64 << 20
RAW_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".avif": "image/avif",
}


def _write_events():
    """Every recent session's write events, tagged with the session and its project root (for preview marks)."""
    from glance import agent

    out = []
    for meta in events.list_sessions()[:60]:
        s = events.get(meta.get("id"))
        if s is None:
            continue
        root = s.meta.get("root") or (
            agent.workdir_of(s.meta) if s.meta.get("grants") else None
        )
        for e in s.events:
            if e.get("kind") == "write":
                out.append(
                    dict(e, session=s.id, data=dict(e.get("data") or {}, root=root))
                )
    return out


def overview():
    """Every recent session for the sidebar and the map: status, colour, access, and what it touched."""
    from glance import agent, providers

    out = []
    for meta in events.list_sessions()[:60]:
        s = events.get(meta.get("id"))
        if s is None:
            continue
        run = agent.runners.get(s.id)
        key = (
            s.id,
            len(s.events),
            json.dumps(s.meta.get("grants")),
            json.dumps(s.meta.get("claims")),
            s.meta.get("title"),
            json.dumps(s.meta.get("commands")),
            json.dumps(s.meta.get("triggers")),
            s.meta.get("group"),
            s.meta.get("deadline"),
            json.dumps(s.meta.get("can_task")),
            json.dumps(s.meta.get("repos")),
            json.dumps(s.meta.get("gates")),
            json.dumps(s.meta.get("gate_results")),
            run and (run.busy, run.waiting_user),
            bool(s.meta.get("no_questions")),
            json.dumps(s.meta.get("schedules")),
            json.dumps(s.meta.get("models")),
            int(time.time() / 2)
            if s.events and s.events[-1].get("kind") != "done"
            else 0,
        )
        cached = _overview_cache.get(s.id)
        if cached and cached[0] == key:
            item = dict(cached[1])
        else:
            evs, root = s.events, s.meta.get("root")
            ended = {e.get("id") for e in evs if e.get("phase") == "end"}
            open_kinds = [
                e["kind"]
                for e in evs
                if e.get("phase") == "start" and e.get("id") not in ended
            ]
            last = evs[-1] if evs else {}
            r = agent.runners.get(s.id)
            needs = [
                {
                    "id": e.get("id"),
                    "kind": e["kind"],
                    "detail": e.get("detail"),
                    "target": e.get("target"),
                    "ts": e.get("ts"),
                    "agent": e.get("agent", "main"),
                    "icon": e.get("icon"),
                    "data": e.get("data") or {},
                }
                for e in evs
                if e.get("phase") == "start"
                and e["kind"] in ("gate", "ask")
                and e.get("id") not in ended
            ]
            held = bool(needs) and (
                r is None or not r.busy or r.waiting_user
            )  # it waits; else it works on meanwhile
            if held:
                status = "waiting"
            elif (r is not None and r.busy) or (
                r is None and open_kinds and last.get("kind") != "done"
            ):
                status = "working"  # (no runner but open actions: a replayed session)
            elif last.get("kind") == "done":
                status = "error" if last.get("exit") else "done"
            else:
                status = "idle"
            # relative targets are relative to where the agent works (a grants-only session has no root of its own)
            if not root and s.meta.get("grants"):
                root = agent.workdir_of(s.meta)
            # a shell file-op landing outside the grants (the sandbox scratch in /tmp or ~/.cache) is still
            # flown there on the map, but it is not where the agent works: it must not move the agent there
            grants = (
                s.meta["grants"]
                if "grants" in s.meta
                else ([{"path": root, "mode": "rw"}] if root else [])
            )
            touched, cursor, fileops = [], None, []
            ends = {x.get("id"): x for x in evs if x.get("phase") == "end"}
            for e in evs:
                if (
                    e.get("kind") in COMMAND_KINDS
                    and e.get("phase") == "start"
                    and (ends.get(e.get("id")) or {}).get("exit") == 0
                ):
                    # a command that moved, copied or created files: drawn on the map as it happens
                    for op, src, dst, many in classify.file_ops(e.get("target") or ""):
                        to = _dest(src, dst, many, root)
                        if not to:
                            continue
                        fileops.append(
                            {
                                "op": op,
                                "from": _abs(src, root) if src else None,
                                "to": to,
                                "ts": ends[e["id"]]["ts"],
                                "agent": e.get("agent", "main"),
                            }
                        )
                        if _in_grants(to, grants):
                            touched.append(
                                {
                                    "path": to,
                                    "kind": "write",
                                    "ts": e["ts"],
                                    "agent": e.get("agent", "main"),
                                    "new": True,
                                }
                            )
                            cursor = to
                elif e.get("kind") in PATH_KINDS and e.get("phase") == "start":
                    # the absolute path recorded when it happened; older events: the target, relative to where it works
                    pth = (
                        e.get("path")
                        if isinstance(e.get("path"), str) and e["path"].startswith("/")
                        else _abs(e.get("target"), root)
                    )
                    if pth:
                        end = (
                            next(
                                (
                                    x
                                    for x in evs[e["seq"] :]
                                    if x.get("id") == e.get("id")
                                    and x.get("phase") == "end"
                                ),
                                None,
                            )
                            if e["kind"] == "write"
                            else None
                        )
                        new = bool(
                            end
                            and end.get("exit") == 0
                            and (end.get("data") or {}).get("new")
                        )
                        touched.append(
                            {
                                "path": pth,
                                "kind": "write" if e["kind"] == "write" else "read",
                                "ts": e["ts"],
                                "agent": e.get("agent", "main"),
                                "new": new,
                            }
                        )
                        if new:
                            fileops.append(
                                {
                                    "op": "create",
                                    "from": None,
                                    "to": pth,
                                    "ts": end["ts"],
                                    "agent": e.get("agent", "main"),
                                }
                            )
                        cursor = pth
            # what the agent is doing right now (icon on its dot on the map) and its last few actions
            open_evs = [
                e
                for e in evs
                if e.get("phase") == "start"
                and e.get("id") not in ended
                and (held or e["kind"] not in ("gate", "ask"))
            ]
            acts = [
                e
                for e in evs
                if e.get("phase") != "end"
                and e.get("kind")
                not in ("wait-model", "start", "done", "access", "think")
            ]
            if held and "gate" in open_kinds:
                action = "gate"
            elif held:
                action = "wait-user"
            elif "wait-model" in open_kinds:
                # the model works on what the agent just did: keep showing that (a tool takes milliseconds, the
                # model seconds, so the map would only ever show the agent waiting); a long wait, or one before
                # anything was done this turn, is thinking
                wm = next(
                    e
                    for e in reversed(evs)
                    if e.get("kind") == "wait-model" and e.get("phase") == "start"
                )
                starts = {e.get("id"): e for e in evs if e.get("phase") == "start"}
                prev = next(
                    (
                        e
                        for e in reversed(evs[: evs.index(wm)])
                        if e.get("kind")
                        not in ("wait-model", "think", "start", "access")
                    ),
                    None,
                )
                if prev is not None and prev.get("phase") == "end":
                    prev = starts.get(prev.get("id"), prev)
                if (
                    prev is None
                    or prev["kind"] == "done"
                    or time.time() - wm["ts"] >= THINK_AFTER
                ):
                    action = "think"
                else:
                    action = prev.get("icon", prev["kind"])
            elif open_evs:
                e = open_evs[-1]
                action = (
                    "wait-command"
                    if time.time() - e["ts"] >= 3
                    and e["kind"] not in ("review", "delegate")
                    else e.get("icon", e["kind"])
                )
            else:
                action = acts[-1].get("icon", acts[-1]["kind"]) if acts else "start"
            trail = [e.get("icon", e["kind"]) for e in acts[-6:]]
            # its commands while they run (and a few seconds after): what runs, and where each program is on disk, for the map
            commands = []
            for e in evs:
                if (
                    e.get("phase") != "start"
                    or not e.get("target")
                    or e.get("path")
                    or not (
                        e.get("kind") in COMMAND_KINDS
                        or (e.get("kind") == "explore" and " " in e["target"])
                    )
                ):
                    continue
                end = ends.get(e.get("id"))
                if end and time.time() - end["ts"] > 6:
                    continue
                commands.append(
                    {
                        "cmd": e["target"][:200],
                        "icon": e.get("icon", e["kind"]),
                        "ts": e["ts"],
                        "agent": e.get("agent", "main"),
                        "end": end["ts"] if end else None,
                        "exit": end.get("exit") if end else None,
                        "programs": [
                            {"name": p, "path": _which(p)}
                            for p in classify.programs(e["target"])[:4]
                        ],
                    }
                )
            # what it looked at last: a picture file it opened, or a screen (glance's screenshot of it when there is one)
            seeing = None
            for e in evs:
                if e.get("kind") != "explore" or e.get("phase") != "start":
                    continue
                tgt, pth = (
                    e.get("target") or "",
                    e.get("path") if isinstance(e.get("path"), str) else "",
                )
                if tgt.startswith("screen: "):
                    shot = ((ends.get(e.get("id")) or {}).get("data") or {}).get("seen")
                    seeing = {
                        "kind": "screen",
                        "label": "this PC's screen"
                        if tgt == "screen: this"
                        else "the remote screen",
                        "url": "/api/seen?session=%s&name=%s" % (s.id, shot)
                        if shot
                        else None,
                        "ts": e["ts"],
                        "agent": e.get("agent", "main"),
                    }
                elif pth and os.path.splitext(pth)[1].lower() in RAW_TYPES:
                    seeing = {
                        "kind": "image",
                        "label": os.path.basename(pth),
                        "path": pth,
                        "url": "/api/raw?path=" + quote(pth),
                        "ts": e["ts"],
                        "agent": e.get("agent", "main"),
                    }
            # its subagents while they run (and a few seconds after): where each is and what it does, for the map
            subagents = []
            for e in evs:
                sub = (
                    (e.get("data") or {}).get("agent")
                    if e.get("kind") in ("delegate", "review")
                    and e.get("phase") == "start"
                    else None
                )
                if not sub:
                    continue
                end = ends.get(e.get("id"))
                if end and time.time() - end["ts"] > 5:
                    continue
                mine = [
                    x for x in evs if x.get("agent") == sub and x.get("phase") != "end"
                ]
                where = next(
                    (t["path"] for t in reversed(touched) if t.get("agent") == sub),
                    None,
                )
                subagents.append(
                    {
                        "id": sub,
                        "role": (e.get("data") or {}).get("role") or "worker",
                        "task": e.get("target"),
                        "path": where,
                        "icon": mine[-1].get("icon", mine[-1]["kind"])
                        if mine
                        else e["kind"],
                        "active": end is None,
                    }
                )
            # what it is thinking now (its latest thinking, else its latest message): the bubble on the map
            last_thought = next(
                (
                    e
                    for e in reversed(evs)
                    if e.get("kind") in ("think", "say") and e.get("detail")
                ),
                None,
            )
            thought = last_thought and {
                "text": last_thought["detail"][:1200],
                "ts": last_thought["ts"],
                "kind": last_thought["kind"],
            }
            # tasks: which one it is on, and when each was started / crossed off / accepted
            tasks = s.meta.get("tasks") or []
            times = [{} for _ in tasks]
            for e in evs:
                if e.get("kind") == "tasks":
                    for k, tk in enumerate((e.get("data") or {}).get("tasks") or []):
                        if k < len(times):
                            times[k].setdefault(tk.get("state"), e["ts"])
            current = next(
                (k + 1 for k, tk in enumerate(tasks) if tk.get("state") == "doing"),
                None,
            )
            # files changed for each task: edits from when it was started (or the previous task ended) until it
            # was last crossed off (redo rounds included)
            last_review = [None] * len(tasks)
            for e in evs:
                if e.get("kind") == "tasks":
                    for k, tk in enumerate((e.get("data") or {}).get("tasks") or []):
                        if k < len(tasks) and tk.get("state") == "review":
                            last_review[k] = e["ts"]
            writes = []
            for e in evs:
                if e.get("kind") == "write" and e.get("phase") == "end":
                    st = next(
                        (
                            x
                            for x in evs
                            if x.get("id") == e.get("id") and x.get("phase") == "start"
                        ),
                        None,
                    )
                    pth = st and _abs(st.get("target"), root)
                    if pth and e.get("exit") == 0:
                        d = e.get("data") or {}
                        writes.append(
                            (
                                e["ts"],
                                pth,
                                d.get("adds", 0),
                                d.get("dels", 0),
                                bool(d.get("new")),
                                d.get("diff") or "",
                            )
                        )
            changes, prev_end = [], (evs[0]["ts"] if evs else 0)
            for k, tk in enumerate(tasks):
                start = times[k].get("doing") or prev_end
                end = (
                    last_review[k]
                    if tk.get("state") in ("review", "accepted", "redo")
                    and last_review[k]
                    else (time.time() if tk.get("state") == "doing" else None)
                )
                files = {}
                if end:
                    for ts, pth, ad, de, new, diff in writes:
                        if start - 0.001 <= ts <= end + 0.001:
                            f = files.setdefault(
                                pth,
                                {
                                    "path": pth,
                                    "adds": 0,
                                    "dels": 0,
                                    "new": False,
                                    "diff": "",
                                },
                            )
                            f["adds"] += ad
                            f["dels"] += de
                            f["new"] = f["new"] or new
                            f["diff"] = (
                                f["diff"] + ("\n" if f["diff"] else "") + diff
                            )[:3000]
                    prev_end = end
                changes.append(list(files.values())[:20])
            # who it talked to (claim questions), for the lines on the map
            talks = []
            for e in evs:
                if e.get("kind") == "claim" and e.get("phase") == "start":
                    end = next(
                        (
                            x
                            for x in evs[e["seq"] :]
                            if x.get("id") == e.get("id") and x.get("phase") == "end"
                        ),
                        None,
                    )
                    talks.append(
                        {
                            "file": (e.get("data") or {}).get("file"),
                            "to": [
                                t["id"] for t in (e.get("data") or {}).get("to", [])
                            ],
                            "ts": end["ts"] if end else e["ts"],
                            "pending": end is None,
                            "granted": bool(
                                end and (end.get("data") or {}).get("granted")
                            ),
                        }
                    )
            # asleep: nothing to do (idle / done), or resting until a set time (usage limit, stuck, trying again)
            rest = next(
                (
                    e
                    for e in reversed(open_evs)
                    if e.get("icon") == "wait-host"
                    and (e.get("data") or {}).get("until")
                ),
                None,
            )
            asleep = status in ("idle", "done") or rest is not None
            item = {
                "id": s.id,
                "title": s.meta.get("title"),
                "root": root,
                "provider": s.meta.get("provider"),
                "models": providers.entries_of(s.meta),
                "group": s.meta.get("group") or "",
                "asleep": asleep,
                "deadline": s.meta.get("deadline"),
                # agents it may give tasks to, and the tasks it gave lately (lines between agents on the map)
                "can_task": s.meta.get("can_task") or [],
                "repos": s.meta.get("repos") or {},
                "gates": s.meta.get("gates") or [],
                "gate_results": s.meta.get("gate_results") or {},
                "record": _record(evs, s.meta),
                "gives": [
                    {
                        "to": (e.get("data") or {}).get("to"),
                        "ts": e["ts"],
                        "task": e.get("detail"),
                    }
                    for e in evs
                    if e.get("kind") == "give"
                ][-5:],
                "sleep_until": (rest.get("data") or {}).get("until") if rest else None,
                "model": s.meta.get("model"),
                "colour": s.meta.get("colour", 0),
                "created": s.meta.get("created"),
                "grants": grants,
                "active": r is not None,
                "closed": bool(s.meta.get("closed")),
                "status": status,
                "touched": touched[-400:],
                "action": action,
                "trail": trail,
                "subagents": subagents[-6:],
                "commands": commands[-4:],
                "seeing": seeing,
                # file triggers (triggers.py) and when they last fired, for the wires and sparks on the map
                "triggers": [
                    dict(
                        {k: t.get(k) for k in ("id", "path", "text", "on")},
                        signal=t.get("signal") or "changed",
                    )
                    for t in s.meta.get("triggers") or []
                ],
                "fires": [
                    {
                        "path": e.get("target"),
                        "ts": e["ts"],
                        "by": (e.get("data") or {}).get("by"),
                        "signal": (e.get("data") or {}).get("signal") or "changed",
                        "changed": ((e.get("data") or {}).get("changed") or [])[:5],
                    }
                    for e in evs
                    if e.get("kind") == "trigger"
                ][-5:],
                "command_rules": s.meta.get("commands")
                or {"default": "allow", "programs": {}},
                "identity": s.meta.get("identity", ""),
                "tasks": tasks,
                "task_times": times,
                "current_task": current,
                "task_changes": changes,
                "no_questions": bool(s.meta.get("no_questions")),
                "schedules": s.meta.get("schedules") or [],
                "needs": [] if s.meta.get("closed") else needs,
                "claims": s.meta.get("claims", []),
                "talks": talks[-20:],
                "fileops": fileops[-30:],
                "cursor": (cursor or root)
                if status in ("working", "waiting")
                else None,
                "thought": thought if status in ("working", "waiting") else None,
            }
            _overview_cache[s.id] = (key, item)
        out.append(item)
    return out


def replay(fixture, speed=1.0, instant=False):
    """Play a fixture (events without seq/ts/session; optional `dt` = seconds before it) into a new session."""
    lines = [
        json.loads(line)
        for line in pathlib.Path(fixture).read_text().splitlines()
        if line.strip()
    ]
    head = lines[0] if lines and lines[0].get("kind") == "start" else {}
    meta = dict(head.get("data", {}))
    if meta.get("root") == "@glance":
        meta["root"] = str(HERE)
    meta.setdefault("title", pathlib.Path(fixture).stem)
    s = events.create(meta)

    def run():
        for ev in lines:
            dt = ev.pop("dt", 0.6)
            if not instant:
                time.sleep(dt / speed)
            kind, phase = ev.pop("kind"), ev.pop("phase", None)
            if kind == "start":
                ev["data"] = meta
            s.emit(kind, phase, **ev)

    if instant:
        run()
    else:
        threading.Thread(target=run, daemon=True).start()
    return s


def main():
    ap = argparse.ArgumentParser(prog="glance-server")
    ap.add_argument(
        "--port", type=int, default=int(os.environ.get("GLANCE_PORT", 47740))
    )
    ap.add_argument("--bind", default="127.0.0.1")
    ap.add_argument("--replay")
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--instant", action="store_true")
    a = ap.parse_args()
    from glance import agent  # registers the answer handler for live sessions

    if a.replay:
        s = replay(a.replay, a.speed, a.instant)
        print("replay session %s" % s.id, flush=True)
    srv = ThreadingHTTPServer((a.bind, a.port), Handler)
    srv.daemon_threads = True
    print("glance on http://%s:%d/" % (a.bind, a.port), flush=True)
    if not a.replay:
        from glance import schedule, triggers

        agent.resume_all()
        schedule.run_forever()
        triggers.run_forever()
        agent.watch_deadlines()
        agent.watch_org()
    srv.serve_forever()


if __name__ == "__main__":
    # run the imported module, not this second copy of it (__main__): agents register their answer handler there
    from glance import server

    server.main()
