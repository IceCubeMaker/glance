"""The agent's tools. Each one emits its own start/end events (that is what the views draw) and returns the
text the model gets back. Paths are relative to the session root; writes outside the root are refused.

run(ctx, name, args) -> (text for the model, is_error)
ctx: Ctx(session, agent, root, spawn, waiter)
"""

import difflib
import fnmatch
import html
import http.client
import ipaddress
import os
import pathlib
import re
import shlex
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from glance import agent, classify, deadcode, events, org, providers
from glance.classify import classify_tool, one_way, programs
from glance.rounds import ALONE

MAX_RESULT = 30_000        # characters of tool output sent back to the model
MAX_EVENT_OUTPUT = 4_000   # characters of output kept in the event log

_MD_SUFFIXES = {".md", ".markdown"}
_MD_READ_REFUSAL = "Markdown files are the user's; agents do not read them"
_MD_WRITE_REFUSAL = "Markdown files are the user's; agents do not write them"
_SPECIAL_WRITE_NAMES = {
    ".glance-keep": deadcode.keep_write_refusal,
    ".glance-allow": deadcode.allow_write_refusal,
}


def _is_markdown(path):
    return pathlib.Path(str(path)).suffix.lower() in _MD_SUFFIXES


def _md_ok(ctx):
    try:
        return "docs" in org.permissions_of(ctx.agent)
    except Exception:
        return False


def _deny_markdown(ctx, path, write=False):
    if _is_markdown(path) and not _md_ok(ctx):
        raise ToolError(_MD_WRITE_REFUSAL if write else _MD_READ_REFUSAL)


def _deny_special_write(path):
    refusal = _SPECIAL_WRITE_NAMES.get(pathlib.Path(path).name)
    if refusal:
        raise ToolError(refusal())

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "result"}


def _obj(props, required):
    return {"type": "object", "properties": props, "required": required}


S = {"type": "string"}
SPECS = [
    {"name": "read", "description": "Read a text file (numbered lines). Use offset/limit for big files.",
     "parameters": _obj({"path": S, "offset": {"type": "integer"}, "limit": {"type": "integer"}}, ["path"])},
    {"name": "describe", "description": "Show the 1-3 line header description of a file or every source file under a folder. Markdown files are skipped.",
     "parameters": _obj({"path": S, "paths": {"type": "array", "items": S}}, [])},
    {"name": "glob", "description": "List files matching a glob pattern such as '**/*.py', under path (default: the working directory).",
     "parameters": _obj({"pattern": S, "path": S}, ["pattern"])},
    {"name": "grep", "description": "Search file contents with a regular expression. Returns path:line:text.",
     "parameters": _obj({"pattern": S, "path": S}, ["pattern"])},
    {"name": "write", "description": "Create or overwrite a file with the given content. If another working agent has "
                                     "claimed the file, it is asked first; give a short reason.",
     "parameters": _obj({"path": S, "content": S, "reason": S}, ["path", "content"])},
    {"name": "edit", "description": "Replace an exact piece of text in a file. old must occur exactly once unless replace_all is "
                                    "true. If another working agent has claimed the file, it is asked first; give a short reason.",
     "parameters": _obj({"path": S, "old": S, "new": S, "replace_all": {"type": "boolean"}, "reason": S}, ["path", "old", "new"])},
    {"name": "bash", "description": "Run a shell command in the project directory. Commands that cannot be undone "
                                    "(deleting recursively, pushing, sending, powering off) need the user's approval: you are told "
                                    "when it is given, then run the same command again. Such a command needs a reason: one "
                                    "sentence on what it is for; the user sees it with the request, and without it the "
                                    "command is refused.",
     "parameters": _obj({"command": S, "timeout": {"type": "integer", "description": "seconds, default 120, max 600"},
                         "reason": {"type": "string", "description": "what the command is for; needed when the user "
                                                                     "has to approve it"}}, ["command"])},
    {"name": "fetch", "description": "Download a web page or file over HTTP(S) and return its text.",
     "parameters": _obj({"url": S}, ["url"])},
    {"name": "plan", "description": "Set or update your plan: the full list of steps with their state. Call it at the start and "
                                    "whenever a step starts, finishes or is dropped.",
     "parameters": _obj({"steps": {"type": "array", "items": _obj({"text": S, "state": {"type": "string", "enum": ["todo", "doing", "done", "dropped"]}}, ["text", "state"])}}, ["steps"])},
    {"name": "tasks", "description": "Mark one of the tasks the user gave you (listed in [glance] notes, by number) as doing or done.",
     "parameters": _obj({"number": {"type": "integer"}, "state": {"type": "string", "enum": ["todo", "doing", "done"]}}, ["number", "state"])},
    {"name": "give_task", "description": "Give another agent a task. Only the agents listed in your [glance] notes as ones you "
                                         "may give tasks to; it works on it on its own (you are not told when it is done).",
     "parameters": _obj({"agent": {"type": "string", "description": "its name"}, "task": S}, ["agent", "task"])},
    {"name": "ask_user", "description": "Ask the user a question. The answer comes later: go on with work that does not depend on it. "
                                        "Offer short options when possible.",
     "parameters": _obj({"question": S, "options": {"type": "array", "items": S}}, ["question"])},
    {"name": "request_access", "description": "Ask the user for access to a file or folder you cannot reach (ro = read, rw = read and "
                                              "write), with the reason. The answer comes later: go on with other work.",
     "parameters": _obj({"path": S, "mode": {"type": "string", "enum": ["ro", "rw"]}, "reason": S}, ["path", "mode", "reason"])},
    {"name": "wait_for_user", "description": "Call this only when nothing is left to do without the user's answers to your requests.",
     "parameters": _obj({}, [])},
    {"name": "spawn_subagent", "description": "Hand a self-contained task to a subagent with the same tools; returns its final "
                                              "report. role 'review' = check finished work without changing it. template = an agent to copy identity and model from.",
     "parameters": _obj({"task": S, "role": {"type": "string", "enum": ["worker", "review"]}, "template": {"type": "string", "description": "optional: title or id of an agent whose identity and model the subagent uses"}}, ["task"])},
    {
        "name": "accept_task",
        "description": "Accept an open task at your desk so you can work on it. You may accept only one task "
        "at a time, and only one whose role matches your seat role in your desk's project. "
        "Give the task id.",
        "parameters": _obj({"task": S}, ["task"]),
    },
    {
        "name": "release_task",
        "description": "Release a task you accepted back to open, so another agent at your desk can take it. "
        "Give the task id.",
        "parameters": _obj({"task": S}, ["task"]),
    },
    {
        "name": "finish_task",
        "description": "Mark your accepted task as done. glance runs the project's tests (sandboxed, shown as "
        "tiles). If they pass, the task is done; if any fail, the task stays accepted and you "
        "get the failing output - fix the cause and call finish_task again. Give the task id and "
        "a short result text.",
        "parameters": _obj({"task": S, "result": S}, ["task"]),
    },
    {
        "name": "message",
        "description": "Send a message to your desk. Give text and optionally 'to' (a desk mate's title or id); "
        "without 'to' it goes to the whole desk. Only desk mates receive it.",
        "parameters": _obj({"text": S, "to": S}, ["text"]),
    },
    {
        "name": "create_task",
        "description": "Create an open task for a role in your project (role by name or id). You must be "
        "seated in that project and your seat role must have the assign permission. The task "
        "is by you. Give role and title, and optionally text.",
        "parameters": _obj({"role": S, "title": S, "text": S}, ["role", "title"]),
    },
    {
        "name": "my_seat",
        "description": "Show your seat, desk, project, permissions, desk mates, accepted task and open tasks of "
        "your role - your current brief at the organisation. Takes no arguments.",
        "parameters": _obj({}, []),
    },
    {
        "name": "dead_code",
        "description": "Show syntax errors, dead code (unused functions, classes, variables, imports, unreachable code), "
        "untyped variables/parameters/returns, naming, goto, long functions, and layout problems "
        "in the project or under path. Code with any of these is refused when you run, test or build it, so fix or remove "
        "the reported code before running. Give path to check a subfolder or file instead of the whole project.",
        "parameters": _obj({"path": S}, []),
    },
    {
        "name": "approve",
        "description": "Approve a proposed task or a review-pending result. Give the task id.",
        "parameters": _obj({"task": S}, ["task"]),
    },
    {
        "name": "reject",
        "description": "Reject a proposed task or a review-pending result with reasons. "
        "Each reason is {quote, why}. When rejecting a spec-group task, every quote must be an exact "
        "substring of the current project description.",
        "parameters": _obj(
            {"task": S,
             "reasons": {"type": "array", "items": _obj({"quote": S, "why": S}, ["quote", "why"])}},
            ["task", "reasons"]),
    },
    {
        "name": "request_change",
        "description": "Ask another project to change. Creates a proposed request in the target project "
        "and a request task for its alignment role. Give project id and text.",
        "parameters": _obj({"project": S, "text": S}, ["project", "text"]),
    },
    {
        "name": "suggest_description",
        "description": "Suggest a change to the current project description. Give text and why.",
        "parameters": _obj({"text": S, "why": S}, ["text", "why"]),
    },
    {
        "name": "submit_draft",
        "description": "Submit a drafted project description (used by draft-description runs).",
        "parameters": _obj({"text": S}, ["text"]),
    },
]
# seeing images and screens through Mirage (a small local vision model, modules/ai/mirage-vision.nix), when installed
if shutil.which("mirage-look"):
    SPECS.append({"name": "look", "description": "See an image or a screen through a local vision model: returns the scene, "
                  "the text it reads (with pixel positions) and the objects it finds. It describes, it does not answer "
                  "questions. read=true reads small text better (slower). screen: 'this' = this PC's screen, "
                  "'remote' = the screen of the machine running the Mirage service (the user allows screen looks once per agent).",
                  "parameters": _obj({"path": S, "screen": {"type": "string", "enum": ["this", "remote"]},
                                      "read": {"type": "boolean"}, "region": {"type": "array", "items": {"type": "integer"},
                                                                              "description": "x, y, width, height in pixels"},
                                      "reason": {"type": "string", "description": "what you want to see there, for the user's "
                                                                                  "approval of a screen look"}}, [])})
SPEC_NAMES = {s["name"] for s in SPECS}


class Ctx:
    """What one agent may touch. `grants` is a list or a callable returning [{path, mode: rw|ro}]; it is
    read again on every call, so access changed in the page applies to the agent's next action."""

    def __init__(self, session, agent, root, spawn=None, waiter=None, stopped=None, grants=None, claims=None, brief=None):
        self.session, self.agent, self.root = session, agent, pathlib.Path(root).resolve()
        self.spawn = spawn        # spawn(task, role, agent_id) -> final text
        self.waiter = waiter      # waiter(kind, fields) -> the user's answer, or {"queued": n}; never blocks (rounds.Rounds.gate)
        self.stopped = stopped or (lambda: False)
        self._grants = grants
        self._default = None
        # claims: object with claim(path), permit(path, reason) -> (ok, message), locked() -> [paths]
        self.claims = claims
        self.brief = brief        # object with set_task(number, state) -> text (the user's task list)

    def grants(self):
        if self._grants is None:
            # no explicit grants: the project folder alone, read+write, under the project-folder rules
            if self._default is None:
                self._default = [{"path": str(check_root(self.root)), "mode": "rw"}]
            return self._default
        g = self._grants() if callable(self._grants) else self._grants
        return normalize_grants(g)

    def emit(self, kind, phase=None, **kw):
        return self.session.emit(kind, phase, agent=self.agent, **kw)

    def claim(self, full):
        if self.claims:
            self.claims.claim(str(full))

    def claim_if_free(self, full):
        if self.claims:
            self.claims.claim_if_free(str(full))

    def permit(self, full, reason):
        """Before editing a file other working agents claimed: ask them (they share, release or deny)."""
        if not self.claims:
            return
        ok, msg = self.claims.permit(str(full), reason)
        if not ok:
            raise ToolError(msg)

    def locked(self):
        return self.claims.locked() if self.claims else []

    def access_text(self, grants=None):
        g = self.grants() if grants is None else grants
        return ", ".join("%s (%s)" % (x["path"], "read+write" if x["mode"] == "rw" else "read-only") for x in g) or "nothing"

    def path(self, p, write=False):
        """Absolute path (symlinks resolved) the agent may read/write right now; anything else is refused."""
        if not isinstance(p, str) or not p:
            raise ToolError("path is required")
        full = (self.root / os.path.expanduser(p)).resolve()
        verb = "write" if write else "read"
        if is_hidden(full):
            raise ToolError("refusing to %s a protected file: %s" % (verb, p))
        grants = self.grants()
        grant = grant_for(full, grants, write)
        if grant is None:
            if write or not any(_inside(full, d) for d in ALWAYS_RO):
                raise ToolError("no %s access to %s. You currently have access to: %s. Use request_access if you need more."
                                % (verb, p, self.access_text(grants)))
        if write:
            grant_root = pathlib.Path(grant["path"])
            rel_parts = full.parts[len(grant_root.parts):]
            if ".git" in rel_parts or in_gitdir(full, grant_root):
                raise ToolError("refusing to write %s: files inside .git (hooks, config) would run outside the sandbox" % p)
        return full

    def can_read(self, full):
        """The same rule as path(), for walking: inside a readable grant (or the system runtime), not protected,
        not inside a no-access cut-out."""
        full = pathlib.Path(full)
        if is_hidden(full):
            return False
        grants = self.grants()
        if grant_for(full, grants) is not None:
            return True
        return not any(_inside(full, g["path"]) for g in grants) and any(_inside(full, d) for d in ALWAYS_RO)

    def rel(self, full):
        try:
            return str(pathlib.Path(full).relative_to(self.root))
        except ValueError:
            return str(full)


class ToolError(Exception):
    pass


class Queued(Exception):
    """The tool needs the user: its request is in the queue, the agent goes on with something else."""


REASON_NEEDED = ("a permission request has to say what it is for: the user was not asked and nothing ran. Call again "
                 "with a reason: one sentence on what this is for and why the user should allow it. glance's tools "
                 "take it as the `reason` argument, Claude Code's Bash as `description`.")


def reason_of(fields):
    """The agent's own explanation of what a permission request is for, or None."""
    reason = (fields.get("data") or {}).get("reason")
    return reason.strip() if isinstance(reason, str) and reason.strip() else None


def ask(ctx, kind, fields):
    """The user's answer to a gate/ask; raises Queued while it is open, ToolError when nobody will answer.
    A permission request (kind "gate") without the agent's reason never reaches the user."""
    if kind == "gate" and not reason_of(fields):
        raise ToolError(REASON_NEEDED)
    ans = ctx.waiter(kind, fields) if ctx.waiter else {"decision": "deny"}
    if ans.get("queued"):
        raise Queued(queued_text(ans["queued"], ctx.agent == "main"))
    if ans.get("alone"):
        raise ToolError(ALONE)
    return ans


def queued_text(n, main=True):
    return ("Request %d is waiting for the user; nothing was run. " % n) + (
        "The user already sees it, do not ask for it a second time. "
        "Go on with everything that does not depend on it, and ask now for other things you will need. You are told the answer. "
        "When nothing else is left to do, call wait_for_user." if main else
        "Do what you can without it and say in your report that the main agent must finish this step.")


def clip(text, n):
    return text if len(text) <= n else text[:n] + "\n… (%d more characters)" % (len(text) - n)


def gate_fields(request, target, detail, reason, **data):
    """The event fields of a permission request: target = what, detail = the risk, data.reason = what it is for."""
    return {"target": target, "detail": detail,
            "data": dict(data, request=request, reason=clip((reason or "").strip(), 500))}


def _need(a, key, msg=None):
    v = a.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ToolError(msg or "%s is required" % key)
    return v


def run(ctx, name, args):
    from glance import repair
    if name not in SPEC_NAMES:
        return repair.unknown_tool(name, SPEC_NAMES), True
    spec = next(s for s in SPECS if s["name"] == name)
    hidden = agent.org_hidden(ctx.session.id) if getattr(ctx, "session", None) else ()
    if name in hidden:
        # draft-description one-off sessions: no org record, only submit_draft allowed
        if not (name == "submit_draft" and getattr(ctx, "session", None) and ctx.session.meta.get("draft_project")):
            return "tool not available: %s" % name, True
    if not isinstance(args, dict) or "_invalid_json" in args:
        got = args.get("_invalid_json") if isinstance(args, dict) else args
        return ("the arguments were not valid JSON (got: %s). Send one JSON object: %s, for example %s"
                % (clip(str(got), 200), repair.signature(spec), repair.example(spec))), True
    wrong = repair.problems(name, args, spec)
    if wrong:   # told precisely, before anything runs (small models get a field wrong more often than not)
        return wrong, True
    try:
        return globals()["t_" + name](ctx, args)
    except Queued as e:
        return str(e), False
    except ToolError as e:
        return str(e), True


def _where(ctx, name, args):
    """The absolute path a file tool works on (for the map; relative targets depend on a workdir that can change):
    the file, the folder searched (glob: the part of the pattern before its first wildcard), else None."""
    p = args.get("path") if isinstance(args.get("path"), str) else None
    if name == "glob" and not p:
        fixed = []
        for part in str(args.get("pattern") or "").split("/"):
            if any(c in part for c in "*?[{"):
                break
            fixed.append(part)
        p = "/".join(fixed) or "."
    if name in ("grep", "list") and not p:
        p = "."
    if name not in ("read", "write", "edit", "glob", "grep", "list", "look") or not p:
        return None
    return str((ctx.root / os.path.expanduser(p)).resolve())


def _paired(ctx, name, args, fn, detail=None):
    """Emit start, run fn() -> (text, is_error, end_data), emit end."""
    def exists(p):
        try:
            return ctx.path(p, write=True).exists()
        except ToolError:
            return False
    kind, icon, target = classify_tool(name, args, exists=exists)
    if name in ("read", "write", "edit") and target:
        try:
            target = ctx.rel(ctx.path(target, write=name != "read"))
        except ToolError:
            pass   # the tool itself reports the refusal
    if name == "grep":
        target = ctx.rel(ctx.path(args["path"])) if args.get("path") else None
    eid = ctx.session.new_id()
    ctx.emit(kind, "start", id=eid, icon=icon, target=target, detail=detail, path=_where(ctx, name, args))
    try:
        text, err, data = fn()
    except ToolError as e:
        ctx.emit(kind, "end", id=eid, exit=1, data={"output": str(e)})
        raise
    except Exception as e:  # a tool bug must not kill the agent
        ctx.emit(kind, "end", id=eid, exit=1, data={"output": "%s: %s" % (type(e).__name__, e)})
        return "%s: %s" % (type(e).__name__, e), True
    ctx.emit(kind, "end", id=eid, exit=1 if err else 0, data=data or None)
    return text, err


# ---------- explore ----------

def _describe_one(ctx, path):
    p = pathlib.Path(path)
    if _is_markdown(p):
        return None
    try:
        rp = p.resolve()
    except OSError:
        rp = p
    rel = ctx.rel(rp)
    if not ctx.can_read(rp) or not p.is_file():
        return "%s: no access" % rel
    status, text, _ = deadcode.parse_file_header(p)
    if status == "ok":
        return "%s: %s" % (rel, text)
    if status == "malformed":
        return "%s: (malformed header: %s)" % (rel, text)
    return "%s: (no description)" % rel

def t_describe(ctx, a):
    def go():
        paths = a.get("paths")
        targets = [it for it in paths if isinstance(it, str) and it.strip()] if isinstance(paths, list) else []
        path = a.get("path")
        if not targets and isinstance(path, str) and path.strip():
            targets = [path]
        if not targets:
            raise ToolError("path or paths is required")
        out = []
        for raw in targets:
            try:
                p = ctx.path(raw)
            except ToolError:
                out.append("%s: no access" % raw)
                continue
            if p.is_dir():
                files = sorted((fp for fp in deadcode._iter_files(p) if not _is_markdown(fp)), key=str)
                extra = max(0, len(files) - 300)
                for fp in files[:300]:
                    line = _describe_one(ctx, fp)
                    if line is not None:
                        out.append(line)
                if extra:
                    out.append("... and %d more files" % extra)
            else:
                line = _describe_one(ctx, p)
                out.append(line if line is not None else "%s: (no description)" % raw)
        return "\n".join(out) if out else "(no files)", False, {"count": len(out)}
    return _paired(ctx, "describe", a, go)

def t_read(ctx, a):
    def go():
        p = ctx.path(a.get("path"))
        _deny_markdown(ctx, p)
        if not p.is_file():
            raise ToolError("no such file: %s" % a.get("path"))
        data = p.read_bytes()
        if b"\0" in data[:2048]:
            return "%s is a binary file (%d bytes)" % (a["path"], len(data)), False, None
        lines = data.decode(errors="replace").splitlines()
        try:
            off, lim = int(a.get("offset") or 1), int(a.get("limit") or 2000)
        except (TypeError, ValueError):
            raise ToolError("offset and limit must be numbers")
        off = max(off, 1)
        lim = 2000 if lim <= 0 else min(lim, 2000)
        chunk = lines[off - 1:off - 1 + lim]
        out = "\n".join("%6d\t%s" % (off + i, l) for i, l in enumerate(chunk))
        if off - 1 + lim < len(lines):
            out += "\n… %d more lines (use offset)" % (len(lines) - (off - 1 + lim))
        ctx.claim_if_free(p)
        return clip(out, MAX_RESULT), False, {"lines": len(lines)}
    return _paired(ctx, "read", a, go)


def _walk(root, ctx=None):
    """Files under root the agent may read: never through a symlink that leads outside root, into a protected
    path, or into a part of a grant cut out with no access."""
    root = pathlib.Path(root).resolve()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and (ctx is None or ctx.can_read(pathlib.Path(dirpath, d))))
        for f in sorted(filenames):
            p = pathlib.Path(dirpath) / f
            real = p.resolve()
            if (real == root or root in real.parents) and not is_hidden(real) and (ctx is None or ctx.can_read(real)):
                yield p


def t_glob(ctx, a):
    def go():
        base = ctx.path(a.get("path") or ".")
        pat = a.get("pattern") or "*"
        allow_md = _md_ok(ctx)
        hits = []
        for p in _walk(base, ctx):
            if not allow_md and _is_markdown(p):
                continue
            if fnmatch.fnmatch(str(p.relative_to(base)), pat) or fnmatch.fnmatch(p.name, pat):
                hits.append(ctx.rel(p))
        out = "\n".join(hits[:500]) + ("\n… %d more" % (len(hits) - 500) if len(hits) > 500 else "")
        return out or "no files match", False, {"count": len(hits)}
    return _paired(ctx, "glob", a, go, detail="glob: %s" % a.get("pattern"))


def t_grep(ctx, a):
    def go():
        pat = a.get("pattern") or ""
        base = ctx.path(a.get("path") or ".")
        allow_md = _md_ok(ctx)
        if base.is_file() and _is_markdown(base) and not allow_md:
            raise ToolError(_MD_READ_REFUSAL)
        if shutil.which("rg"):
            cmd = ["rg", "-n", "--no-heading", "--max-columns", "300"]
            if not allow_md:
                cmd += ["--glob", "!*.md", "--glob", "!*.markdown"]
            cmd += ["-e", pat, str(base)]
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if r.returncode == 2:
                raise ToolError(r.stderr.strip() or "rg failed")
            keep = []
            for line in r.stdout.splitlines():
                fpath = line.split(":", 1)[0]
                try:
                    rp = pathlib.Path(fpath).resolve()
                except OSError:
                    rp = pathlib.Path(fpath)
                if not allow_md and _is_markdown(rp):
                    continue
                if ctx.can_read(rp):
                    keep.append(line)
            out = "\n".join(keep[:500]).replace(str(ctx.root) + "/", "")
            if len(keep) > 500:
                out += "\n… %d more matches" % (len(keep) - 500)
        else:
            try:
                rx = re.compile(pat)
            except re.error as e:
                raise ToolError("bad pattern: %s" % e)
            rows = []
            files = [base] if base.is_file() else _walk(base, ctx)
            for p in files:
                if not allow_md and _is_markdown(p):
                    continue
                try:
                    for i, line in enumerate(p.read_text(errors="replace").splitlines(), 1):
                        if rx.search(line):
                            rows.append("%s:%d:%s" % (ctx.rel(p), i, line[:300]))
                            if len(rows) >= 500:
                                break
                except OSError:
                    continue
                if len(rows) >= 500:
                    break
            out = "\n".join(rows)
        return out or "no matches", False, None
    return _paired(ctx, "grep", a, go, detail="grep: %s" % (a.get("pattern") or "")[:60])


# ---------- write ----------
def _diff(old, new, name):
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), name, name, lineterm="", n=2))
    adds = sum(1 for l in lines if l.startswith("+") and not l.startswith("+++"))
    dels = sum(1 for l in lines if l.startswith("-") and not l.startswith("---"))
    return "\n".join(lines[2:])[:MAX_EVENT_OUTPUT], adds, dels


def _write_target(ctx, a):
    p = ctx.path(a.get("path"), write=True)
    _deny_markdown(ctx, p, write=True)
    _deny_special_write(p)
    ctx.permit(p, a.get("reason"))
    return p


def t_write(ctx, a):
    def go():
        p = _write_target(ctx, a)
        content = a.get("content")
        if not isinstance(content, str):
            raise ToolError("content must be a string")
        new = not p.exists()
        old = "" if new else p.read_text(errors="replace")
        refusal = deadcode.suppression_or_test_delete_refusal(ctx.rel(p), old, content, new_file=new)
        if refusal:
            raise ToolError(refusal)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        ctx.claim(p)
        diff, adds, dels = _diff(old, content, ctx.rel(p))
        return ("created" if new else "wrote") + " %s (%d lines)" % (ctx.rel(p), content.count("\n") + 1), False, \
            {"adds": adds, "dels": dels, "new": new, "lines": content.count("\n") + 1, "diff": diff, "path": str(p)}
    return _slop_checked(_paired(ctx, "write", a, go), a.get("content"))


def t_edit(ctx, a):
    def go():
        p = _write_target(ctx, a)
        if not p.is_file():
            raise ToolError("no such file: %s" % a.get("path"))
        old_text, new_text = a.get("old"), a.get("new")
        if not isinstance(old_text, str) or not isinstance(new_text, str) or not old_text:
            raise ToolError("old and new must be strings and old must not be empty")
        text = p.read_text(errors="replace")
        n = text.count(old_text)
        if n == 0:
            raise ToolError("old text not found in %s" % a["path"])
        if n > 1 and not a.get("replace_all"):
            raise ToolError("old text occurs %d times in %s; add more context or set replace_all" % (n, a["path"]))
        result = text.replace(old_text, new_text) if a.get("replace_all") else text.replace(old_text, new_text, 1)
        refusal = deadcode.suppression_or_test_delete_refusal(ctx.rel(p), text, result, new_file=False)
        if refusal:
            raise ToolError(refusal)
        p.write_text(result)
        ctx.claim(p)
        diff, adds, dels = _diff(text, result, ctx.rel(p))
        return "edited %s (%d replacement%s)" % (ctx.rel(p), n if a.get("replace_all") else 1, "s" if n > 1 and a.get("replace_all") else ""), \
            False, {"adds": adds, "dels": dels, "lines": result.count("\n") + 1, "diff": diff, "path": str(p)}
    return _slop_checked(_paired(ctx, "edit", a, go), a.get("new"))


# comments that explain a workaround away: the next agent copies the workaround (Lauren Tan's team bans them by lint).
# The agent is told at once, in the result of the write that added one.
SLOP_COMMENT = re.compile(r"(#|//|--|/\*|\*|<!--)\s*.*\b(workaround|work around|hack|hacky|for now|temporar(y|ily)|quick fix|"
                          r"band-?aid|kludge|to be safe|just in case|not sure why|somehow)\b", re.I)


def _slop_checked(result, text):
    out, err = result
    if err or not isinstance(text, str):
        return result
    found = [ln.strip() for ln in text.splitlines() if SLOP_COMMENT.search(ln)][:3]
    if found:
        out += ("\n[glance] This adds a comment that explains a workaround away (%s). Fix the root cause instead and "
                "drop the comment; the next agent would copy the workaround." % " | ".join(clip(f, 120) for f in found))
    return out, err


# ---------- commands ----------
# Shell commands run in bubblewrap, allowlist style:
#  - filesystem read-only; the project is the only writable place (plus private /tmp and ~/.cache)
#  - $HOME is an empty tmpfs with only HOME_KEEP mapped back read-only (nix profile, git config)
#  - /run is empty except the system profile (no D-Bus, Wayland, agents, docker, tailscaled, cups sockets)
#  - own user/pid/ipc/uts namespaces and own network namespace; pasta gives internet but no path to the
#    host's own ports (-T/-U none, --no-map-gw); without pasta there is no network at all
#  - the project's .git/hooks and .git/config are read-only (they would run later outside the sandbox)
# The one-way-door regexes stay as the second layer (pushing, sending, deleting inside the project).
HOME_KEEP = [".local/state/nix", ".config/nixpkgs"]   # git gets a cleaned ~/.gitconfig (name/email only)
RUN_KEEP = ["/run/current-system", "/run/booted-system", "/run/wrappers", "/run/opengl-driver", "/run/opengl-driver-32"]
# protected even inside a project (and refused by the file tools)
HIDDEN = ["~/.ssh", "~/.gnupg", "~/.password-store", "~/.aws", "~/.config/gh", "~/.local/share/opencode",
          "~/.config/glance", "~/.config/age", "~/.local/share/keyrings", "/etc/nixos/secrets"]
HIDDEN_FILES = ["~/.netrc", "~/.git-credentials", "~/.claude.json"]
GIT_READONLY = [".git/hooks"]   # config stays writable (git remote add); the git guard checks it
SYSTEM_DIRS = ["/nix", "/usr", "/etc", "/run", "/var", "/proc", "/sys", "/dev", "/boot", "/bin", "/lib", "/lib64", "/sbin"]
# fine for a subfolder, never as the project itself (they hold other programs' files and sockets)
SHARED_TOPS = ["/tmp", "/var/tmp", "/mnt", "/media", "/home", "/srv", "/opt", "/root"]


def _inside(path, parent):
    path, parent = pathlib.Path(path), pathlib.Path(parent)
    return path == parent or parent in path.parents


def hidden_paths():
    return [pathlib.Path(os.path.expanduser(d)) for d in HIDDEN], [pathlib.Path(os.path.expanduser(f)) for f in HIDDEN_FILES]


def is_hidden(full):
    dirs, files = hidden_paths()
    return any(_inside(full, d) for d in dirs) or any(full == f for f in files)


NET_FS = ("autofs", "nfs", "nfs4", "cifs", "smb3", "smbfs", "sshfs", "9p", "davfs")


def net_mounts():
    """Mount points of network/FUSE filesystems (read from /proc/mounts, nothing is touched: probing a
    stale sshfs mount hangs)."""
    out = set()
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) > 2 and (parts[2] in NET_FS or parts[2].startswith("fuse")):
                    out.add(parts[1].replace("\\040", " "))
    except OSError:
        pass
    return out


def on_net_mount(path):
    mounts = net_mounts()
    p = pathlib.Path(path)
    return any(str(q) in mounts for q in [p] + list(p.parents))


# ---------- grants: what each agent may reach ----------
ALWAYS_RO = ["/nix", "/etc", "/usr", "/bin", "/sbin", "/lib", "/lib64"]   # runtime every agent reads (not written)
NO_GRANT = ["/proc", "/sys", "/dev", "/run"]                               # never granted, nor any folder holding them


def normalize_grants(grants):
    out, seen = [], set()
    for g in grants or []:
        if not isinstance(g, dict) or not isinstance(g.get("path"), str) or not g["path"].startswith("/"):
            continue   # only folders and files on this PC (world tiles like @/devices/… cannot be granted yet)
        mode = g.get("mode") if g.get("mode") in ("rw", "none") else "ro"
        key = (g["path"], mode)
        if key not in seen:
            seen.add(key)
            out.append({"path": g["path"], "mode": mode})
    return sorted(out, key=lambda g: (len(g["path"]), g["path"]))


def grant_for(full, grants, write=False):
    """The most specific grant covering `full` (a deeper grant overrides a wider one), if it allows the access."""
    best = None
    for g in grants:
        if _inside(full, g["path"]) and (best is None or len(g["path"]) > len(best["path"])):
            best = g
    if best is None or best["mode"] == "none" or (write and best["mode"] != "rw"):
        return None
    return best


def _check_tree(p):
    """Refuse trees that are too big to check or hold a socket (a socket lets commands reach other programs)."""
    import stat
    n = 0
    for dirpath, dirnames, filenames in os.walk(p):
        n += len(dirnames) + len(filenames)
        if n > SCAN_LIMIT:
            raise ToolError("%s has more than %d files and folders; too big for glance's safety checks, grant sub-folders" % (p, SCAN_LIMIT))
        for f in filenames:
            try:
                if stat.S_ISSOCK(os.lstat(os.path.join(dirpath, f)).st_mode):
                    raise ToolError("%s contains a socket (%s); sockets would let commands reach other programs"
                                    % (p, os.path.join(dirpath, f)))
            except OSError:
                pass


def check_grant(path, mode):
    """Validate one grant the user gives an agent; returns the normalised grant."""
    import stat
    if mode not in ("rw", "ro", "none"):
        raise ToolError("mode must be rw, ro or none")
    raw = pathlib.Path(os.path.expanduser(str(path))).absolute()
    if on_net_mount(raw):
        raise ToolError("%s is on a network mount; copy it locally first" % raw)
    p = raw.resolve()
    if not p.exists():
        raise ToolError("%s does not exist" % p)
    for d in NO_GRANT:
        if _inside(p, d) or _inside(pathlib.Path(d), p):
            raise ToolError("%s cannot be granted: it is or contains %s (system internals and sockets)" % (p, d))
    if mode == "none":   # taking access away inside a granted folder: nothing to check
        return {"path": str(p), "mode": mode}
    if is_hidden(p):
        raise ToolError("%s is protected (keys and secrets) and is never given to agents" % p)
    if p.is_dir():
        _check_tree(p)
    elif stat.S_ISSOCK(os.lstat(p).st_mode):
        raise ToolError("%s is a socket" % p)
    return {"path": str(p), "mode": mode}


def check_root(root):
    """Refuse project folders that would hand the agent the user's home or the system.
    Returns the resolved root."""
    raw = pathlib.Path(os.path.expanduser(str(root))).absolute()
    if on_net_mount(raw):   # checked before resolve(): resolving a stale network mount hangs
        raise ToolError("the project folder is on a network mount (%s); copy it locally first" % raw)
    root = raw.resolve()
    home = pathlib.Path(os.path.expanduser("~")).resolve()
    if not root.is_dir():
        raise ToolError("not a directory: %s" % root)
    if _inside(home, root):
        raise ToolError("the project folder may not be your home folder or contain it (%s); pick a project inside it" % root)
    for d in SHARED_TOPS:
        if root == pathlib.Path(d):
            raise ToolError("the project folder may not be %s itself; pick a folder inside it" % d)
    for d in SYSTEM_DIRS:
        if _inside(root, d) and not _inside(root, "/var/tmp"):
            # /etc/nixos too: it is rebuilt as root, so the agent works in a worktree/copy instead
            raise ToolError("the project folder may not be a system folder (%s); for /etc/nixos use a git worktree" % root)
    dirs, _ = hidden_paths()
    for d in dirs:
        if _inside(root, d):
            raise ToolError("the project folder is inside a protected folder (%s); pick another folder" % d)
    for name in (".ssh", ".gnupg"):
        if (root / name).exists():
            raise ToolError("the project folder contains %s; pick a narrower folder" % name)
    _scan(root)   # refuses projects too big to check completely
    sock = _find_socket(root)
    if sock:
        raise ToolError("the project folder contains a socket (%s); sockets would let commands reach other programs" % sock)
    return root


def _find_socket(root):
    import stat
    for dirpath, dirnames, filenames in os.walk(root):
        for f in filenames:
            try:
                if stat.S_ISSOCK(os.lstat(os.path.join(dirpath, f)).st_mode):
                    return os.path.join(dirpath, f)
            except OSError:
                pass
    return None


def host_addresses():
    """This machine's own non-loopback addresses (blackholed inside the sandbox)."""
    try:
        import json as _json
        out = subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, timeout=5).stdout
        return [a["local"] for i in _json.loads(out) for a in i.get("addr_info", [])
                if not a["local"].startswith(("127.", "::1", "fe80:"))]
    except (OSError, ValueError, subprocess.SubprocessError):
        return []


NET_SETUP = ('while [ "$1" != "--" ]; do case "$1" in *:*) ip -6 route add blackhole "$1/128";; '
             '*) ip route add blackhole "$1/32";; esac 2>/dev/null; shift; done; shift; exec "$@"')


def sandbox_gitconfig():
    """A ~/.gitconfig for the sandbox with only user.name/email (no credential helpers, tokens, aliases)."""
    from glance.events import state_dir
    lines = ["[user]"]
    for key in ("name", "email"):
        try:
            v = subprocess.run(["git", "config", "--global", "user." + key], capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            v = ""
        if v and "\n" not in v:
            lines.append("\t%s = %s" % (key, v))
    f = state_dir() / "sandbox-gitconfig"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("\n".join(lines) + "\n")
    return f


def sandbox_argv(root, grants=None, locked=()):
    """bwrap (inside pasta) command prefix. The filesystem is an allowlist: the system runtime read-only, an
    empty home with the nix profile and a cleaned gitconfig, and exactly the agent's grants. `root` is the
    working directory; without `grants` the project folder alone is granted read+write."""
    if os.environ.get("GLANCE_SANDBOX") == "0":
        return []
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise ToolError("bubblewrap (bwrap) is not installed, so commands cannot be sandboxed. "
                        "Install it or set GLANCE_SANDBOX=0 to run commands unconfined.")
    if grants is None:
        grants = [{"path": str(check_root(root)), "mode": "rw"}]
    grants = normalize_grants(grants)
    home = pathlib.Path(os.path.expanduser("~"))
    pasta = os.environ.get("GLANCE_PASTA") or shutil.which("pasta")
    pre = []
    if pasta:
        pre = [pasta, "--config-net", "--quiet", "-T", "none", "-U", "none", "--no-map-gw", "--"]
        ip = shutil.which("ip")
        if ip:
            pre += ["sh", "-c", NET_SETUP.replace("ip ", ip + " "), "glance-net"] + host_addresses() + ["--"]
    argv = [bwrap, "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run"]
    for path in ALWAYS_RO:
        if os.path.islink(path):
            argv += ["--symlink", os.readlink(path), path]
        elif os.path.isdir(path):
            argv += ["--ro-bind", path, path]
    for path in RUN_KEEP:
        if os.path.exists(path):
            argv += ["--ro-bind", path, path]
    argv += ["--tmpfs", str(home)]
    for rel in HOME_KEEP:
        kept = home / rel
        if kept.exists():
            argv += ["--ro-bind", str(kept), str(kept)]
    nix_profile = home / ".nix-profile"
    if nix_profile.is_symlink():
        argv += ["--symlink", os.readlink(nix_profile), str(nix_profile)]
    argv += ["--ro-bind", str(sandbox_gitconfig()), str(home / ".gitconfig"), "--tmpfs", str(home / ".cache")]
    for grant in grants:
        path = grant["path"]
        if not os.path.exists(path):
            continue
        if grant["mode"] == "none":
            argv += ["--tmpfs", path] if os.path.isdir(path) else ["--ro-bind", "/dev/null", path]
        else:
            argv += ["--bind" if grant["mode"] == "rw" else "--ro-bind", path, path]
    hidden_dirs, hidden_files = hidden_paths()
    visible = [g["path"] for g in grants if g["mode"] != "none"] + ALWAYS_RO
    for hidden in hidden_dirs:
        if hidden.is_dir() and any(_inside(hidden, v) for v in visible):
            argv += ["--tmpfs", str(hidden)]
    for hidden in hidden_files:
        if hidden.is_file() and any(_inside(hidden, v) for v in visible):
            argv += ["--ro-bind", "/dev/null", str(hidden)]
    for path in locked:
        if os.path.isfile(path) and grant_for(pathlib.Path(path), grants, write=True):
            argv += ["--ro-bind", path, path]
    for grant in grants:
        if grant["mode"] != "rw":
            continue
        for rel in GIT_READONLY:
            full = os.path.join(grant["path"], rel)
            if os.path.exists(full):
                argv += ["--ro-bind", full, full]
    argv += ["--unshare-user", "--uid", str(os.getuid()), "--gid", str(os.getgid()),
             "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--new-session", "--die-with-parent"]
    if not pasta:
        argv.append("--unshare-net")
    for var in UNSET_ENV:
        argv += ["--unsetenv", var]
    cwd = str(root) if grant_for(pathlib.Path(root).resolve(), grants) else "/tmp"
    argv += ["--chdir", cwd]
    return pre + argv


UNSET_ENV = ["DBUS_SESSION_BUS_ADDRESS", "SSH_AUTH_SOCK", "GPG_AGENT_INFO", "DISPLAY", "WAYLAND_DISPLAY",
             "XAUTHORITY", "SWAYSOCK", "MANGO_INSTANCE_SIGNATURE"]


# ---------- git guard ----------
# Hooks and many config keys make git run programs. Sandboxed code must not leave any behind for the user's
# next (unconfined) git command, however it got there. After every sandboxed command:
#  - every gitdir in the project is found by structure (HEAD + objects/refs/commondir), whatever its name
#  - each of its config files is read with git's own parser; if it changed and uses any key outside
#    SAFE_GIT_KEYS, the old content is restored (or the file removed / reset when it is new)
#  - hooks that are new or changed are removed/restored; new `.git` files/symlinks (gitdir pointers) removed
# Projects too big to scan completely are refused by check_root, so nothing hides behind a scan limit.
SAFE_GIT_KEYS = re.compile(
    r"^(core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode|symlinks)"
    r"|extensions\.(objectformat|refstorage)|init\.defaultbranch|user\.(name|email)"
    r"|remote\..+\.(url|fetch)|branch\..+\.(remote|merge))$")
DEFAULT_GIT_CONFIG = "[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n\tlogallrefupdates = true\n"
SCAN_LIMIT = 300_000


def _scan(root):
    """(gitdirs, git pointer paths) anywhere under root, without following symlinked dirs."""
    gitdirs, pointers, n = [], [], 0
    for dirpath, dirnames, filenames in os.walk(root):
        n += len(dirnames) + len(filenames)
        if n > SCAN_LIMIT:
            raise ToolError("the project has more than %d files and folders; too big for glance's safety checks" % SCAN_LIMIT)
        names = set(dirnames) | set(filenames)
        if "HEAD" in filenames and names & {"objects", "refs", "commondir"}:
            gitdirs.append(pathlib.Path(dirpath))
        if ".git" in filenames or (".git" in dirnames and os.path.islink(os.path.join(dirpath, ".git"))):
            pointers.append(pathlib.Path(dirpath, ".git"))
    return gitdirs, pointers


def _config_files(g):
    files = [g / "config", g / "config.worktree"]
    if (g / "worktrees").is_dir():
        for w in (g / "worktrees").iterdir():
            files += [w / "config", w / "config.worktree"]
    return files


def _read(p):
    try:
        return ("link", os.readlink(p)) if p.is_symlink() else ("file", p.read_bytes()) if p.is_file() else None
    except OSError:
        return None


def _check_dirs(root, gitdirs):
    """The gitdirs plus every directory their `commondir` files point to (git reads config and hooks from
    there). Targets outside the project are left out: the sandbox cannot write there."""
    root = pathlib.Path(root).resolve()
    dirs = list(gitdirs)
    for g in gitdirs:
        cd = g / "commondir"
        if cd.is_file():
            try:
                target = (g / cd.read_text().strip()).resolve()
            except OSError:
                continue
            if (target == root or root in target.parents) and target not in dirs:
                dirs.append(target)
    return dirs


def git_snapshot(root):
    gitdirs, pointers = _scan(root)
    snap = {}
    for g in _check_dirs(root, gitdirs):
        for f in _config_files(g):
            snap[str(f)] = _read(f)
        if (g / "hooks").is_dir() and not (g / "hooks").is_symlink():
            for h in (g / "hooks").iterdir():
                snap[str(h)] = _read(h)
    for ptr in pointers:
        snap[str(ptr)] = _read(ptr)
    return snap


def git_config_safe(path):
    """True if git parses the file and every key in it is in SAFE_GIT_KEYS."""
    try:
        r = subprocess.run(["git", "config", "--file", str(path), "--list", "--null"], capture_output=True, timeout=10,
                           env={"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_NOSYSTEM": "1", "HOME": "/nonexistent"})
    except (OSError, subprocess.SubprocessError):
        return False
    if r.returncode != 0:
        return False
    keys = [e.split(b"\n", 1)[0].decode(errors="replace").lower() for e in r.stdout.split(b"\0") if e]
    return all(SAFE_GIT_KEYS.match(k) for k in keys)


def _remove(p):
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    else:
        p.unlink()


def _restore(p, old):
    if p.exists() or p.is_symlink():
        _remove(p)
    if old and old[0] == "file":
        p.write_bytes(old[1])
    elif old and old[0] == "link":
        os.symlink(old[1], p)


def git_guard(root, before):
    """Undo git hook/config/pointer changes made since `before`; returns the paths that were undone."""
    undone = []
    gitdirs, pointers = _scan(root)
    for g in _check_dirs(root, gitdirs):
        for f in _config_files(g):
            now, old = _read(f), before.get(str(f))
            if now == old or now is None:
                continue
            if now[0] == "file" and git_config_safe(f):
                continue
            if old is None and f == g / "config":
                _restore(f, ("file", DEFAULT_GIT_CONFIG.encode()))
            else:
                _restore(f, old)
            undone.append(str(f))
        hooks = g / "hooks"
        if hooks.is_symlink() or (hooks.exists() and not hooks.is_dir()):
            _remove(hooks)
            undone.append(str(hooks))
        elif hooks.is_dir():
            for h in list(hooks.iterdir()):
                now, old = _read(h), before.get(str(h))
                if h.name.endswith(".sample") and now and now[0] == "file":
                    continue   # git never runs *.sample (git init creates them)
                if now != old or now is None:   # new, changed, or a directory
                    _restore(h, old)
                    undone.append(str(h))
    found = {str(g.resolve()) for g in gitdirs}
    for ptr in pointers:
        now = _read(ptr)
        if now == before.get(str(ptr)):
            continue
        # a new/changed pointer may stay only if it leads to a gitdir the guard has just checked
        # (git worktree add); anything else (a symlink, a pointer elsewhere) is undone
        target = None
        if now and now[0] == "file":
            m = re.match(rb"gitdir:\s*(.+?)\s*$", now[1])
            if m:
                target = str((ptr.parent / m.group(1).decode(errors="replace")).resolve())
        if target not in found:
            _restore(ptr, before.get(str(ptr)))
            undone.append(str(ptr))
    return undone


def in_gitdir(full, root):
    """True if `full` is a git pointer or lies inside a gitdir (found by structure) within the project."""
    full = pathlib.Path(full)
    if full.name == ".git":
        return True
    for anc in [full] + list(full.parents):
        if anc == root or root not in anc.parents:
            break
        if (anc / "HEAD").is_file() and any((anc / n).exists() for n in ("objects", "refs", "commondir")):
            return True
    return False


def test_counts(output):
    """(passed, failed) from common test runner summaries, else None."""
    m = re.search(r"Ran (\d+) tests?", output)
    if m:
        total = int(m.group(1))
        f = re.search(r"FAILED \(([^)]*)\)", output)
        bad = sum(int(x) for x in re.findall(r"(?:failures|errors)=(\d+)", f.group(1))) if f else 0
        return total - bad, bad
    p = re.search(r"(\d+) passed", output)
    f = re.search(r"(\d+) (?:failed|error)", output)
    if p or f:
        return int(p.group(1)) if p else 0, int(f.group(1)) if f else 0
    m = re.search(r"test result: \w+\. (\d+) passed; (\d+) failed", output)
    if m:
        return int(m.group(1)), int(m.group(2))
    return None


# which programs an agent may run, set by the user on the map like file access: meta["commands"] =
# {"default": "allow"|"ask"|"deny", "programs": {"git": "allow"|"ask"|"deny", ...}}; nothing set = every program runs
COMMAND_MODES = ("allow", "ask", "deny")


def command_rule(meta, cmd):
    """(mode, programs it applies to): the strictest rule over the programs the command runs."""
    rules = meta.get("commands") or {}
    default, progs = rules.get("default", "allow"), rules.get("programs") or {}
    worst, which = "allow", []
    for p in programs(cmd):
        m = progs.get(p, default)
        if COMMAND_MODES.index(m) > COMMAND_MODES.index(worst):
            worst, which = m, [p]
        elif m == worst and m != "allow":
            which.append(p)
    return worst, which


# GitHub repos the user gave the agent (meta["repos"] = {"owner/name": {push, force, prs, issues}}): pushing to them,
# their pull requests and issues need no approval. Only when the whole command is those operations plus harmless git
# commands (anything else mixed in, a cd, or git -C: asked as before); the push target is checked where it really
# goes (git remote get-url --push), and hooks are off for the run, which happens outside the sandbox like an approved one.
REPO_PERMS = ("push", "force", "prs", "issues")
REPO_SAFE = re.compile(r"^git (add|commit|status|log|diff|fetch|pull|checkout|switch|branch|show|rev-parse|tag|"
                       r"remote( -v| get-url .*)?$|stash( push| pop| list)?$)(\s|$)|^(ls|cat|echo|pwd|true)(\s|$)")
GITHUB_URL = re.compile(r"github\.com[:/]+([\w.-]+)/([\w.-]+?)(\.git)?/?$", re.I)
NO_HOOKS_ENV = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.hooksPath", "GIT_CONFIG_VALUE_0": "/dev/null"}
NO_HOOKS_PREFIX = "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null; "


def repo_name(url):
    """owner/name (lower case) of a GitHub URL, else None."""
    m = GITHUB_URL.search(url or "")
    return ("%s/%s" % (m.group(1), m.group(2))).lower() if m else None


def _remote_repo(cwd, remote):
    if "://" in remote or remote.startswith("git@"):
        return repo_name(remote)
    try:
        r = subprocess.run(["git", "-C", str(cwd), "remote", "get-url", "--push", remote], capture_output=True, text=True, timeout=5,
                           env=dict(os.environ, **NO_HOOKS_ENV))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return repo_name(r.stdout.strip()) if r.returncode == 0 else None


def repo_covered(meta, cmd, cwd):
    """True when every part of the command is a GitHub operation the user allowed on that repo, or harmless git."""
    repos = {k.lower(): v for k, v in (meta.get("repos") or {}).items()}
    if not repos or re.search(r"\bgit\s+(-C|--git-dir|--work-tree|-c)\b", cmd) or re.search(r"(^|[;&|(]\s*)(cd|pushd)\s", cmd):
        return False
    covered = False
    for seg in classify.segments(cmd):
        if not one_way(seg):
            if not REPO_SAFE.search(seg):
                return False   # something else mixed in: asked as before
            continue
        w = seg.split()
        if w[:2] == ["git", "push"]:
            args = w[2:]
            pos = [a for a in args if not a.startswith("-")]
            repo = _remote_repo(cwd, pos[0] if pos else "origin")
            force = any(a in ("-f", "--force", "--delete", "-d", "--mirror") or a.startswith("--force") for a in args) \
                or any(p.startswith("+") or p.startswith(":") for p in pos[1:])
            need = ("push", "force") if force else ("push",)
        elif w[:2] in (["gh", "pr"], ["gh", "issue"]):
            rflag = next((w[i + 1] for i, a in enumerate(w[:-1]) if a in ("-R", "--repo")), None)
            repo = (rflag.lower() if rflag and "/" in rflag and "://" not in rflag else repo_name(rflag)) if rflag else _remote_repo(cwd, "origin")
            need = ("prs",) if w[1] == "pr" else ("issues",)
        else:
            return False   # another one-way command (rm -r, gh release, git reset --hard ...): asked as before
        perms = repos.get(repo or "")
        if not perms or not all(perms.get(p) for p in need):
            return False
        covered = True
    return covered


def command_refusal(which):
    return ("Not allowed: the user has not allowed you to run %s (they set which programs you may run on the map). Do not "
            "try to get around it; do it another way, or ask the user." % ", ".join(which))


KILL_WHY = "stops/kills a process"
KILL_MARKER = "GLANCE_SESSION_ID"
_KILL_SIGNALS = {
    "HUP", "INT", "QUIT", "ILL", "TRAP", "ABRT", "BUS", "FPE", "KILL", "USR1",
    "SEGV", "USR2", "PIPE", "ALRM", "TERM", "STKFLT", "CHLD", "CONT", "STOP",
    "TSTP", "TTIN", "TTOU", "URG", "XCPU", "XFSZ", "VTALRM", "PROF", "WINCH",
    "IO", "POLL", "PWR", "SYS",
}
_KILL_DROP_FLAGS = {
    "-c", "--count", "-l", "--list-name", "-a", "--list-full",
    "-e", "--echo", "-q", "--quiet",
}
_KILLALL_PLAIN = {"-q", "--quiet", "-v", "--verbose", "-e", "--exact", "-w", "--wait"}
_TEXT_PROGRAMS = {
    "echo", "printf", "grep", "egrep", "fgrep", "rg", "cat", "head", "tail", "less",
    "more", "wc", "cut", "tr", "basename", "dirname", "true", "false", "test", "[",
    "sort", "uniq",
}


def _is_signal_arg(token):
    if re.fullmatch(r"-\d+", token or ""):
        return True
    m = re.fullmatch(r"-(?:SIG)?([A-Z0-9]+)", token or "")
    return bool(m and m.group(1) in _KILL_SIGNALS)


def _proc_environ(pid):
    try:
        raw = pathlib.Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    env = {}
    for item in raw.split(b"\0"):
        if b"=" in item:
            key, value = item.split(b"=", 1)
            env[key.decode(errors="replace")] = value.decode(errors="replace")
    return env


def _pid_owned_by_session(pid, sid):
    if not sid or pid <= 1 or pid == os.getpid():
        return False
    env = _proc_environ(pid)
    return env is not None and env.get(KILL_MARKER) == sid


def _segment_program(seg):
    try:
        words = shlex.split(seg)
    except ValueError:
        words = (seg or "").split()
    return os.path.basename(words[0]) if words else ""


def _raw_segments(command):
    """Quote-aware split on ; & | and newlines, keeping each segment's quotes so shlex reparses spaced args."""
    out, buf, quote, i = [], [], None, 0
    s = command or ""
    while i < len(s):
        c = s[i]
        if quote:
            buf.append(c)
            if c == "\\" and quote == '"' and i + 1 < len(s):
                buf.append(s[i + 1]); i += 2; continue
            if c == quote:
                quote = None
            i += 1; continue
        if c in ("'", '"'):
            quote = c; buf.append(c); i += 1; continue
        if c == "&" and ((i > 0 and s[i - 1] == ">") or (i + 1 < len(s) and s[i + 1] == ">")):
            buf.append(c); i += 1; continue
        if c in ";&|\n":
            seg = "".join(buf).strip()
            if seg:
                out.append(seg)
            buf = []
            if c in ";&|" and i + 1 < len(s) and s[i + 1] == c:
                i += 2
            else:
                i += 1
            continue
        buf.append(c); i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


_WRAPPERS = {"sudo", "doas", "env", "command", "nice", "nohup", "timeout", "exec", "time"}
_WRAPPER_VALUE_OPTS = {
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "--user", "--group", "--chdir", "--host", "--prompt", "--role", "--type"},
    "doas": {"-u", "-C"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "nice": {"-n", "--adjustment"},
}
_ENV_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _invocation(seg):
    """(program, args) for one raw shell segment after peeling env assignments and wrappers; ("", []) if unparsable."""
    try:
        tokens = shlex.split(seg)
    except ValueError:
        return "", []
    i = 0
    while i < len(tokens):
        base = os.path.basename(tokens[i])
        if _ENV_ASSIGN.match(tokens[i]):
            i += 1; continue
        if base in _WRAPPERS:
            wrapper = base; i += 1
            if wrapper == "timeout":
                while i < len(tokens) and tokens[i].startswith("-"):
                    i += 2 if tokens[i] in ("-s", "--signal", "-k", "--kill-after") else 1
                if i < len(tokens) and not tokens[i].startswith("-"):
                    i += 1
                continue
            value_opts = _WRAPPER_VALUE_OPTS.get(wrapper, set())
            while i < len(tokens) and tokens[i].startswith("-"):
                opt = tokens[i]; i += 1
                if opt in value_opts:
                    i += 1
            continue
        return base, tokens[i + 1:]
    return "", []


def _literal_kill_pids(seg):
    try:
        args = shlex.split(seg)[1:]
    except ValueError:
        return None
    pids = []
    end_options = False
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--" and not end_options:
            end_options = True
            i += 1
            continue
        if not end_options and a.startswith("-") and a != "-":
            if a in ("-s", "--signal", "-n"):
                i += 2
                continue
            i += 1
            continue
        if a.isdigit():
            pids.append(int(a))
        elif end_options and re.fullmatch(r"-\d+", a):
            return None
        else:
            return None
        i += 1
    return pids


def _pgrep_pids(argv):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode not in (0, 1):
        return None
    if r.returncode == 1:
        return []
    pids = []
    for line in r.stdout.splitlines():
        m = re.match(r"\s*(\d+)", line)
        if m:
            pids.append(int(m.group(1)))
    return pids


def _pkill_targets(seg):
    argv = ["pgrep"]
    try:
        args = shlex.split(seg)[1:]
    except ValueError:
        return None
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-h", "--help", "-V", "--version"):
            return None
        if a == "--signal":
            i += 2
            continue
        if a.startswith("--signal=") or _is_signal_arg(a):
            i += 1
            continue
        if a in _KILL_DROP_FLAGS:
            i += 1
            continue
        if a in ("-d", "--delimiter"):
            i += 2
            continue
        argv.append(a)
        i += 1
    return _pgrep_pids(argv)


def _killall_targets(seg):
    names = []
    try:
        args = shlex.split(seg)[1:]
    except ValueError:
        return None
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-h", "--help", "-V", "--version"):
            return None
        if a == "--signal":
            i += 2
            continue
        if a.startswith("--signal=") or _is_signal_arg(a):
            i += 1
            continue
        if a in _KILLALL_PLAIN:
            i += 1
            continue
        if a.startswith("-"):
            return None
        names.append(a)
        i += 1
    if not names:
        return None
    pids = []
    for name in names:
        found = _pgrep_pids(["pgrep", "-x", "--", name])
        if found is None:
            return None
        pids.extend(found)
    return pids


def host_kill_authorized(cmd, sid):
    """True only when every one-way action is process control whose resolved targets all carry this session's marker."""
    if not sid:
        return False
    hits = classify.one_way_hits(cmd)
    if not hits or any(why != KILL_WHY for _, why in hits):
        return False
    saw = False
    for raw in _raw_segments(cmd):
        prog, _args = _invocation(raw)
        if prog in _TEXT_PROGRAMS:
            continue
        if not prog or prog in ("systemctl", "xkill"):
            if re.search(r"\b(systemctl|xkill)\b", raw):
                return False
            continue
        if prog == "kill":
            pids = _literal_kill_pids(raw)
        elif prog == "pkill":
            pids = _pkill_targets(raw)
        elif prog == "killall":
            pids = _killall_targets(raw)
        else:
            if re.search(r"\b(kill|pkill|killall)\b", raw):
                return False
            continue
        saw = True
        if not pids:
            return False
        for pid in pids:
            if not _pid_owned_by_session(pid, sid):
                return False
    return saw


def bash_sandbox_active():
    return os.environ.get("GLANCE_SANDBOX", "1") != "0" and bool(shutil.which("bwrap"))


def kill_self_authorized(cmd, ctx):
    """Process-control command that needs no human: the pid-namespace sandbox can only signal its own processes, and on
    the host every target must carry the session marker. Service control is handled separately (service_stop_authorized)."""
    sid = str(getattr(getattr(ctx, "session", None), "id", "") or "")
    hits = classify.one_way_hits(cmd)
    if not hits or any(why != KILL_WHY for _, why in hits):
        return False
    if any(_segment_program(seg) in ("systemctl", "xkill") for seg, _ in hits):
        return False
    if bash_sandbox_active():
        return True
    return host_kill_authorized(cmd, sid)


_UNIT_ACTIONS_START = {"start", "restart", "reload-or-restart", "try-restart", "force-reload"}
_UNIT_ACTIONS_STOP = {"stop", "kill"}
_SYSTEMCTL_VALUE_OPTS = {
    "-t", "--type", "--state", "--job-mode", "--root", "--host", "-M", "--machine",
    "--signal", "--kill-whom", "--kill-mode", "-o", "--output", "--property", "-p",
}
_PROTECTED_UNIT_PATTERNS = (
    "opencode*", "glance*", "systemd-*", "dbus*", "user@*", "ssh*", "tailscale*",
    "NetworkManager*", "systemd-networkd*", "systemd-resolved*", "systemd-logind*",
)


def _unit_registry_root():
    override = os.environ.get("GLANCE_KILL_REGISTRY")
    if override:
        return pathlib.Path(override)
    return pathlib.Path(os.path.expanduser("~/.local/state/glance/session-owned/started"))


def _safe_name(value):
    return re.sub(r"[^A-Za-z0-9@._:-]", "_", value)


def _self_unit_names():
    names = set()
    try:
        cgroup = pathlib.Path("/proc/self/cgroup").read_text()
    except OSError:
        return names
    for m in re.finditer(r"[A-Za-z0-9_.@-]+\.(?:service|scope|slice)", cgroup):
        names.add(m.group(0))
    return names


def _unit_protected(unit, self_units):
    if unit in self_units:
        return True
    import fnmatch
    return any(fnmatch.fnmatchcase(unit, pat) for pat in _PROTECTED_UNIT_PATTERNS)


def _normalize_unit(name):
    name = name.strip()
    if name and "." not in os.path.basename(name):
        return name + ".service"
    return name


def _parse_systemctl(raw):
    """(scope, action, units, safe) for one systemctl segment; safe=False on globs/--all we cannot attribute."""
    prog, args = _invocation(raw)
    if prog != "systemctl":
        return None
    scope = "user" if "--user" in args else "system"
    if "--system" in args:
        scope = "system"
    action = None
    units = []
    safe = True
    i = 0
    after_action = False
    while i < len(args):
        a = args[i]
        if not after_action and a in (_UNIT_ACTIONS_START | _UNIT_ACTIONS_STOP | {"enable", "disable"}):
            action = a
            after_action = True
            i += 1
            continue
        if a in ("--user", "--system"):
            i += 1
            continue
        if a == "--all":
            safe = False
            i += 1
            continue
        if a.startswith("-"):
            if a in _SYSTEMCTL_VALUE_OPTS and "=" not in a and i + 1 < len(args):
                i += 2
            else:
                i += 1
            continue
        if after_action:
            if any(ch in a for ch in "*?["):
                safe = False
            units.append(_normalize_unit(a))
        i += 1
    if action == "enable" and "--now" in args:
        action = "start"
    elif action == "disable" and "--now" in args:
        action = "stop"
    elif action in ("enable", "disable"):
        action = None
    return scope, action, units, safe


def _record_unit_start(sid, scope, unit):
    if not sid or not unit:
        return
    path = _unit_registry_root() / _safe_name(sid) / scope / _safe_name(unit)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
    except OSError:
        pass


def _unit_started_by_session(sid, scope, unit):
    return (_unit_registry_root() / _safe_name(sid) / scope / _safe_name(unit)).exists()


def record_unit_starts(cmd, sid):
    """Remember units this session explicitly starts/restarts, so a later stop can be attributed to it."""
    if not sid:
        return
    for raw in _raw_segments(cmd):
        prog, args = _invocation(raw)
        if prog == "systemctl":
            parsed = _parse_systemctl(raw)
            if not parsed:
                continue
            scope, action, units, _safe = parsed
            if action == "start":
                for unit in units:
                    _record_unit_start(sid, scope, unit)
        elif prog == "systemd-run":
            scope = "user" if "--user" in args else "system"
            unit = None
            for i, a in enumerate(args):
                if a.startswith("--unit="):
                    unit = a.split("=", 1)[1]
                elif a in ("--unit", "-u") and i + 1 < len(args):
                    unit = args[i + 1]
            if unit:
                _record_unit_start(sid, scope, _normalize_unit(unit))


def service_stop_authorized(cmd, sid):
    """True only when every systemctl stop/kill targets a non-protected unit this same session started/restarted."""
    if not sid:
        return False
    self_units = _self_unit_names()
    saw = False
    for raw in _raw_segments(cmd):
        if not re.search(r"\bsystemctl\b", raw):
            continue
        parsed = _parse_systemctl(raw)
        if not parsed:
            return False
        scope, action, units, safe = parsed
        if action not in _UNIT_ACTIONS_STOP:
            continue
        if not safe or not units:
            return False
        saw = True
        for unit in units:
            if _unit_protected(unit, self_units):
                return False
            if not _unit_started_by_session(sid, scope, unit):
                return False
    return saw


def _project_root(ctx):
    # project root of its org seat (org.project_of) or else the session's working directory
    proj = None
    try:
        proj = org.project_of(ctx.agent)
    except Exception:
        proj = None
    root = deadcode.project_root(proj, ctx.root)
    return pathlib.Path(root) if root else ctx.root


def _limit_setting(ctx, name):
    try:
        proj = org.project_of(ctx.agent)
    except Exception:
        proj = None
    if isinstance(proj, dict) and proj.get(name) is not None:
        return proj.get(name)
    meta = getattr(getattr(ctx, "session", None), "meta", None) or {}
    return meta.get(name)

def _max_function_lines(ctx):
    return _limit_setting(ctx, "max_function_lines")


def _deadcode_limits(ctx):
    return dict(
        max_function_lines=_limit_setting(ctx, "max_function_lines"),
        max_complexity=_limit_setting(ctx, "max_complexity"),
        max_nesting=_limit_setting(ctx, "max_nesting"),
        max_tiny_classes=_limit_setting(ctx, "max_tiny_classes"),
        max_line_length=_limit_setting(ctx, "max_line_length"),
    )


def _deadcode_check_for_tool(ctx, a):
    target = a.get("path")
    root = _project_root(ctx)
    kwargs = _deadcode_limits(ctx)
    if isinstance(target, str) and target.strip():
        p = ctx.path(target)
        if p.is_dir():
            return deadcode.check(p, **kwargs)
        return deadcode.check(root, paths=[p], **kwargs)
    return deadcode.check(root, **kwargs)


def _gate_deadcode(ctx, cmd):
    if deadcode.touches_keep(cmd):
        if ".glance-allow" in (cmd or "") and deadcode._touches_named_file(cmd, ".glance-allow"):
            return deadcode.allow_write_refusal()
        return deadcode.keep_write_refusal()
    kind = classify_tool("bash", {"command": cmd})[0]
    if kind not in deadcode.GATE_KINDS:
        return None
    if kind == "run" and not classify.code_run(cmd):
        return None
    proj = None
    try:
        proj = org.project_of(ctx.agent)
    except Exception:
        proj = None
    if not deadcode.gate_enabled(ctx.session.meta, proj):
        return None
    root = deadcode.project_root(proj, ctx.root)
    if not root:
        return None
    baseline = None
    try:
        baseline = (ctx.session.meta or {}).get("deadcode_baseline")
    except Exception:
        baseline = None
    res = deadcode.check(root, baseline=baseline, **_deadcode_limits(ctx))
    if res.get("problems"):
        return deadcode.gate_message(res, limit=60)
    return None

def t_dead_code(ctx, a):
    def go():
        res = _deadcode_check_for_tool(ctx, a)
        return deadcode.format(res), False, {"problems": len(res.get("problems") or []), "skipped": len(res.get("skipped") or [])}
    return _paired(ctx, "dead_code", a, go)

def _bash_writes_markdown(cmd):
    s = cmd or ""
    if not re.search(r'\.md(?:arkdown)?\b', s):
        return False
    if re.search(r'[>&]+\s*\S*\.md(?:arkdown)?\b', s):
        return True
    if re.search(r'\btee\b[^\n|;]*\.md(?:arkdown)?\b', s):
        return True
    if re.search(r'\bsed\b[^\n|;]*-i[^\n|;]*\.md(?:arkdown)?\b', s):
        return True
    if re.search(r'\b(?:mv|cp|touch|install|dd)\b[^\n|;]*\.md(?:arkdown)?\b', s):
        return True
    return False

def t_bash(ctx, a):
    cmd = _need(a, "command")
    if not _md_ok(ctx) and _bash_writes_markdown(cmd):
        raise ToolError(_MD_WRITE_REFUSAL)
    # group rules (org)
    agent_rec = org.load().get("agents", {}).get(ctx.session.id)
    if agent_rec:
        role = org.role_of(ctx.session.id) or {}
        group = role.get("group")
        if group == "alignment":
            proj = org.project_of(ctx.session.id) or {}
            check = str((proj.get("check") or "./check")).strip()
            if cmd.strip() != check:
                return "alignment agents may only run the project check command: %s" % check, True
        elif group == "spec":
            kind0 = classify_tool("bash", a)[0]
            if kind0 != "test":
                return "spec agents may only run test commands", True
    rule, which = command_rule(ctx.session.meta, cmd)
    if rule == "deny":
        return command_refusal(which), True
    refusal = _gate_deadcode(ctx, cmd)
    if refusal:
        return refusal, True
    why = one_way(cmd)
    sid = str(ctx.session.id)
    owned_process = why == KILL_WHY and rule != "ask" and kill_self_authorized(cmd, ctx)
    owned_service = why == KILL_WHY and rule != "ask" and service_stop_authorized(cmd, sid)
    if owned_process or owned_service:
        why = None
    approved = repo_ok = False
    if owned_service:
        approved = True   # systemctl needs the host user manager, so the proven stop runs outside the pid namespace
    if why and rule != "ask" and repo_covered(ctx.session.meta, cmd, ctx.root):   # a GitHub repo the user gave it
        why, approved, repo_ok = None, True, True
    if why or rule == "ask":
        detail = why or "the user wants to be asked before %s runs" % ", ".join(which)
        answer = ask(ctx, "gate", gate_fields("command", cmd, detail, a.get("reason"), cwd=str(ctx.root)))
        if answer.get("decision") != "approve":
            return "The user denied this command (%s). Do not try to get around it; ask or continue without it." % detail, True
        approved = bool(why)   # only a one-way command runs outside the sandbox once approved

    if not bash_sandbox_active() or approved:
        record_unit_starts(cmd, sid)

    def go():
        try:
            timeout = min(max(int(a.get("timeout") or 120), 1), 600)
        except (TypeError, ValueError):
            timeout = 120
        cmd2 = deadcode.with_warning_flags(cmd)
        # an approved one-way command runs as the user (git push needs ~/.ssh); everything else in the sandbox
        locked = ctx.locked()
        argv = ["bash", "-c", cmd2] if approved else sandbox_argv(ctx.root, grants, locked) + ["bash", "-c", cmd2]
        env = dict(os.environ)
        env[KILL_MARKER] = str(ctx.session.id)
        env["CFLAGS"] = (env.get("CFLAGS", "") + " -Werror=parentheses").strip()
        env["CXXFLAGS"] = (env.get("CXXFLAGS", "") + " -Werror=parentheses").strip()
        if repo_ok:
            env.update(NO_HOOKS_ENV)
        proc = subprocess.Popen(argv, cwd=ctx.root if ctx.root.is_dir() else "/tmp", stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True,
                                env=env)
        deadline = time.time() + timeout
        out = b""
        try:
            while True:
                try:
                    out, _ = proc.communicate(timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    if time.time() > deadline or ctx.stopped():
                        os.killpg(proc.pid, signal.SIGKILL)
                        out, _ = proc.communicate()
                        text = out.decode(errors="replace")
                        reason = "stopped" if ctx.stopped() else "timed out after %d s" % timeout
                        return clip(text, MAX_RESULT) + "\n[%s]" % reason, True, {"output": clip(text, MAX_EVENT_OUTPUT), "timeout": True}
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
        text = out.decode(errors="replace")
        if locked and "Read-only file system" in text:
            text += ("\n[glance] Files claimed by other working agents are read-only for commands: %s. "
                     "Use edit/write on them: that asks those agents for permission." % ", ".join(locked[:10]))
        data = {"output": clip(text, MAX_EVENT_OUTPUT)}
        counts = test_counts(text)
        if counts:
            data["passed"], data["failed"] = counts
        body = clip(text, MAX_RESULT) + ("\n[exit %d]" % proc.returncode if proc.returncode else "")
        return body or "(no output)", proc.returncode != 0, data
    grants = ctx.grants()
    rw = [g["path"] for g in grants if g["mode"] == "rw" and os.path.isdir(g["path"])]
    snaps = None if approved else {g: git_snapshot(g) for g in rw}
    try:
        text, err = _paired(ctx, "bash", a, go)
    finally:
        # however the command ended (exit, timeout, Stop), nothing it did to git hooks/config survives
        undone = [u for g, snap in (snaps or {}).items() for u in git_guard(g, snap)]
        if undone:
            ctx.emit("error", detail="blocked: git hook/config changes undone (%s)" % ", ".join(ctx.rel(u) for u in undone)[:300])
    if undone:
        text += "\n[glance: git hooks/config changes were undone: %s]" % ", ".join(ctx.rel(u) for u in undone)
    kind = classify_tool("bash", a)[0]
    if err and kind == "test":
        ctx.emit("error", detail="tests failed: " + cmd[:80])
    if kind == "test":   # the same tests failing again after a fix: attack the premise, not a third fix
        fails = ctx.session.__dict__.setdefault("test_fails", {})
        fails[cmd] = fails.get(cmd, 0) + 1 if err else 0
        if fails[cmd] >= 2:
            text += ("\n[glance] Attack the Premise: these tests failed %d times in a row. Before another fix, write down "
                     "the assumption your fixes share and test it." % fails[cmd])
    return text, err


def local_host(host):
    """True for this PC or the local network: agents may not reach it (its own server would hand out files)."""
    name = (host or "").strip("[]").lower()
    if not name or name == "localhost":
        return True
    if name.endswith((".local", ".lan", ".internal", ".ts.net", ".localhost")):
        return True
    try:
        addresses = [ipaddress.ip_address(name)]
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in socket.getaddrinfo(name, None)]
        except (OSError, ValueError, UnicodeError):
            return False
    return any(address.is_private or address.is_loopback or address.is_link_local
               or address.is_reserved or address.is_unspecified
               or address in ipaddress.ip_network("100.64.0.0/10") for address in addresses)


def web_host(url):
    """The host a URL goes to, refusing the forms parsers disagree about (user@host, backslash)."""
    head = url.split("?", 1)[0].split("#", 1)[0]
    if "\\" in head or "@" in head:
        raise ToolError("URLs with a backslash or user@ are not fetched (parsers disagree on their host)")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise ToolError("only http(s) URLs")
    host = parts.hostname or ""
    if local_host(host):
        raise ToolError("%s is this PC or the local network, which agents cannot reach" % (host or "that address"))
    return host


def _check_peer(sock):
    """Refuse a connection whose peer is this PC, however the name resolved."""
    address = sock.getpeername()[0]
    if local_host(address):
        raise ToolError("%s is this PC or the local network, which agents cannot reach" % address)


class _CheckedPeer:
    """Checks the address it actually connected to, so a name that only resolves to this PC at connect time is refused."""

    def connect(self):
        super().connect()
        try:
            _check_peer(self.sock)
        except ToolError:
            self.close()
            raise


class _GuardedHTTPConnection(_CheckedPeer, http.client.HTTPConnection):
    pass


class _GuardedHTTPSConnection(_CheckedPeer, http.client.HTTPSConnection):
    pass


class _GuardedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_GuardedHTTPConnection, req)


class _GuardedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_GuardedHTTPSConnection, req)


class _NoLocalRedirects(urllib.request.HTTPRedirectHandler):
    """A public URL must not redirect the agent onto this PC (the glance server serves any file)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        host = urllib.parse.urlsplit(newurl).hostname or ""
        if local_host(host):
            from_host = urllib.parse.urlsplit(req.full_url).hostname or "the address"
            raise ToolError("%s redirects to %s, this PC or the local network" % (from_host, host or "that address"))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _web_opener():
    return urllib.request.build_opener(_GuardedHTTPHandler, _GuardedHTTPSHandler, _NoLocalRedirects)


def t_fetch(ctx, a):
    def go():
        url = a.get("url") or ""
        web_host(url)
        req = urllib.request.Request(url, headers={"User-Agent": "glance/0.1"})
        try:
            with _web_opener().open(req, timeout=30) as r:
                raw = r.read(400_000)
                ctype = r.headers.get("Content-Type", "")
        except urllib.error.HTTPError as e:
            return "HTTP %d" % e.code, True, {"status": e.code}
        except ToolError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ToolError("fetch failed: %s" % getattr(e, "reason", e))
        text = raw.decode(errors="replace")
        if "html" in ctype:
            text = re.sub(r"(?is)<(script|style)\b.*?</\1>", "", text)
            text = html.unescape(re.sub(r"<[^>]+>", " ", text))
            text = re.sub(r"[ \t]+", " ", re.sub(r"\n\s*\n+", "\n\n", text)).strip()
        return clip(text, MAX_RESULT), False, {"bytes": len(raw)}
    return _paired(ctx, "fetch", a, go)


# ---------- look (Mirage) ----------
def t_look(ctx, a):
    screen, path = a.get("screen"), a.get("path")
    if bool(screen) == bool(path):
        raise ToolError("give either path (an image file) or screen ('this' or 'remote')")
    if screen:
        if screen not in ("this", "remote"):
            raise ToolError("screen is 'this' or 'remote'")
        # a screen shows more than the agent's grants: the user allows it once per agent
        if not ctx.session.meta.get("screen_ok"):
            ans = ask(ctx, "gate", gate_fields("screen", "screen: " + screen,
                                               "wants to look at %s screen" % ("this PC's" if screen == "this" else "the remote machine's"),
                                               a.get("reason"), icon="explore"))
            if ans.get("decision") != "approve":
                raise ToolError("the user did not allow looking at the screen")
            ctx.session.meta["screen_ok"] = True
            ctx.session.save_meta()

    def go():
        cmd = ["mirage-look"]
        shot = screenshot(ctx.session) if screen == "this" else None
        if path:
            cmd.append(str(ctx.path(path)))
        elif shot:   # glance's own picture of the screen: the agent looks at it, the user sees the same picture
            cmd.append(str(ctx.session.dir / "seen" / shot))
        else:
            cmd.append("--screen" if screen == "this" else "--remote-screen")
        if a.get("read"):
            cmd.append("--read")
        region = a.get("region")
        if region:
            if not (isinstance(region, list) and len(region) == 4 and all(isinstance(v, int) and v >= 0 for v in region)):
                raise ToolError("region is [x, y, width, height] in pixels")
            cmd += ["--region", ",".join(map(str, region))]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            raise ToolError("the vision model took too long")
        if r.returncode != 0:
            return clip((r.stderr or r.stdout).strip() or "mirage-look failed", 2000), True, {"seen": shot} if shot else None
        data = {"output": clip(r.stdout, MAX_EVENT_OUTPUT)}
        if shot:
            data["seen"] = shot
        if region:
            data["region"] = region
        return clip(r.stdout, MAX_RESULT), False, data
    return _paired(ctx, "look", a, go)


SEEN_NAME = re.compile(r"^[0-9a-f]{4}-\d+\.png$")


def screenshot(session):
    """A picture of this PC's screen in the session's folder (seen/<name>.png), or None (no grim, no Wayland screen).
    Only the newest 20 are kept."""
    grim = shutil.which("grim")
    if not grim or not os.environ.get("WAYLAND_DISPLAY"):
        return None
    folder = session.dir / "seen"
    try:
        folder.mkdir(exist_ok=True)
        name = session.new_id() + ".png"
        r = subprocess.run([grim, str(folder / name)], capture_output=True, timeout=15)
        if r.returncode != 0 or not (folder / name).exists():
            return None
        for old in sorted(folder.glob("*.png"), key=lambda p: p.stat().st_mtime)[:-20]:
            old.unlink()
        return name
    except (OSError, subprocess.TimeoutExpired):
        return None


# ---------- plan / ask / subagent ----------
def t_plan(ctx, a):
    steps = a.get("steps")
    if not isinstance(steps, list) or not all(isinstance(s, dict) and isinstance(s.get("text"), str) for s in steps):
        raise ToolError("steps must be a list of {text, state}")
    clean = [{"text": s["text"][:200], "state": s.get("state") if s.get("state") in ("todo", "doing", "done", "dropped") else "todo"}
             for s in steps[:30]]
    ctx.emit("plan", data={"steps": clean})
    note = ctx.brief.attach_plan(clean) if ctx.brief else ""
    return "plan updated (%d steps)%s" % (len(clean), note), False


def t_tasks(ctx, a):
    if ctx.brief is None:
        raise ToolError("there is no task list")
    try:
        number = int(a.get("number"))
    except (TypeError, ValueError):
        raise ToolError("number must be the task's number")
    if a.get("state") not in ("todo", "doing", "done"):
        raise ToolError("state must be todo, doing or done")
    tasks = ctx.session.meta.get("tasks") or []
    task = tasks[number - 1] if 1 <= number <= len(tasks) else {}
    if a["state"] == "done" and task.get("min_minutes") and (task.get("worked") or 0) < task["min_minutes"] * 60:
        # the user wants this task worked on for a while: "finished" early means there is more to find
        left = max(1, round(task["min_minutes"] - (task.get("worked") or 0) / 60))
        return ("Task %d cannot be done yet: the user wants it worked on for %d minutes (%d min so far, about %d left). "
                "Keep working on it. Look for more to do within this task: edge cases, tests for untested paths, error "
                "handling and messages, docs, removing dead code, simplifying, performance, and a reviewer subagent "
                "trying to break it." % (number, task["min_minutes"], int((task.get("worked") or 0) / 60), left)), True
    if a["state"] == "done" and task:
        # the checks decide, not the agent's word: the task's own, then the ones for every task of this agent (lint,
        # types, tests); each runs like any command (sandboxed, shown on the map)
        results = ctx.session.meta.setdefault("gate_results", {})
        for kind, cmd in ([("its check", task["check"])] if task.get("check") else []) + \
                [("the check for every task", g) for g in ctx.session.meta.get("gates") or []]:
            out, failed = t_bash(ctx, {"command": cmd, "timeout": 600})
            if kind == "its check":
                task["checked"] = {"ok": not failed, "ts": time.time(), "check": cmd}
            else:
                results[cmd] = {"ok": not failed, "ts": time.time()}
            if failed:
                task["check_fails"] = task.get("check_fails", 0) + 1
                ctx.session.save_meta()
                premise = ("\n[glance] Attack the Premise: this is the %s time a fix failed this check. Stop fixing: write "
                           "down the assumption your fixes share and test it first." % _nth(task["check_fails"])) \
                    if task["check_fails"] >= 2 else ""
                return ("Task %d is not done: %s failed.\n$ %s\n%s\nFix the cause (not the check) and mark it done again.%s"
                        % (number, kind, cmd, clip(out, 4000), premise)), True
        task.pop("check_fails", None)
        ctx.session.save_meta()
    return ctx.brief.set_task(number, a["state"]), False


def _nth(n):
    return {2: "second", 3: "third"}.get(n, "%dth" % n)


def t_give_task(ctx, a):
    """Another agent gets a task (only agents the user allowed this one to give tasks to)."""
    if ctx.brief is None or not hasattr(ctx.brief, "give_task"):
        raise ToolError("only the main agent can give tasks")
    agent = _need(a, "agent", "agent is required: its name, as listed in your [glance] notes")
    task = _need(a, "task")
    return ctx.brief.give_task(agent.strip(), task.strip()), False


def t_ask_user(ctx, a):
    q = _need(a, "question")
    opts = [o for o in (a.get("options") or []) if isinstance(o, str)][:6]
    answer = ask(ctx, "ask", {"icon": "wait-user", "detail": q, "data": {"options": opts} if opts else None})
    if not answer.get("answer"):
        return "The user did not answer.", True
    return "The user answered: %s" % answer["answer"], False


def t_request_access(ctx, a):
    mode = a.get("mode")
    if mode not in ("ro", "rw"):
        raise ToolError("mode must be ro (read) or rw (read and write)")
    path = _need(a, "path")
    reason = _need(a, "reason", "give the reason: the user sees it")
    # checked before asking: protected folders and network mounts are refused, the user sees the real path
    g = check_grant(ctx.root / os.path.expanduser(path), mode)
    if grant_for(pathlib.Path(g["path"]), ctx.grants(), write=mode == "rw"):
        return "You already have this access to %s." % g["path"], False
    ans = ask(ctx, "gate", gate_fields("access", g["path"], clip(reason.strip(), 1000), reason,
                                       icon="access", path=g["path"], mode=mode))
    if ans.get("decision") != "approve":
        return "The user denied access to %s. Do not work around it." % g["path"], True
    return "You now have %s access to %s." % ("read+write" if ans.get("mode") == "rw" else "read-only", g["path"]), False


def t_wait_for_user(ctx, a):
    if ctx.brief is None:
        raise ToolError("only the main agent waits for the user")
    return ctx.brief.wait_for_user(), False


def t_spawn_subagent(ctx, a):
    task = _need(a, "task")
    if ctx.spawn is None:
        raise ToolError("subagents cannot start their own subagents")
    role = "review" if a.get("role") == "review" else "worker"
    kind = "review" if role == "review" else "delegate"
    template = a.get("template")
    call = None
    model_note = ""
    identity = ""
    if template is not None:
        template = _need(a, "template", "template must be an agent title or session id")
        tid = template if events.get(template) else None
        if tid is None:
            for m in events.list_sessions():
                s = events.get(m.get("id"))
                if s and (s.meta.get("title") or "") == template.strip():
                    tid = s.id
                    break
        if tid is None:
            names = sorted(filter(None, ((events.get(m.get("id")).meta.get("title") or m.get("id")) for m in events.list_sessions())))
            raise ToolError("unknown template %r; agents: %s" % (template, ", ".join(names)))
        ts = events.get(tid)
        identity = ts.meta.get("identity") or ""
        try:
            prov = providers.get(ts.meta.get("provider"), ts.meta.get("model"))
            if getattr(prov, "engine", None) != "claude-code":
                call = prov.chat
                model_note = " (model %s of %s)" % (
                    ts.meta.get("model"),
                    ts.meta.get("title") or tid,
                )
            else:
                model_note = " (parent's model; %s is claude-code)" % (
                    ts.meta.get("title") or tid
                )
        except providers.ProviderError:
            model_note = " (parent's model; %s could not be used)" % (
                ts.meta.get("title") or tid
            )
    sid = ctx.session.new_id()
    agent_id = "%s-%s" % (role, sid)
    system = agent.SUB_SYSTEM.format(review=agent.REVIEW if role == "review" else "")
    if identity:
        system += "\n\nYour identity:\n" + identity
    ctx.emit(kind, "start", id=sid, target=task[:200], data={"agent": agent_id, "role": role})
    try:
        report, ok = ctx.spawn(
            task, role, agent_id, template=template, call=call, system=system
        )
    except Exception as e:
        ctx.emit(kind, "end", id=sid, exit=1, data={"output": str(e)})
        return "subagent failed: %s" % e, True
    data = {"output": clip(report or "", MAX_EVENT_OUTPUT)}
    if role == "review":
        m = re.search(r"\b(PASS|FAIL)\b", report or "")
        if m:
            data["verdict"] = m.group(1)
    ctx.emit(kind, "end", id=sid, exit=0 if ok else 1, data=data)
    return "Subagent report%s:\n" % model_note + (report or "(empty)"), not ok


# ---------- org tools ----------


def _desk_mate_id(sid, to):
    """Resolve 'to' (a desk mate title or id) to a desk mate's session id, else None."""
    mates = org.desk_mates(sid)
    for mid in mates:
        if mid == to or agent.title_of(mid) == to:
            return mid
    return None


def _org(fn):
    try:
        return fn()
    except org.OrgError as e:
        raise ToolError(str(e))


def t_accept_task(ctx, a):
    task = _need(a, "task")
    sid = ctx.session.id
    t = _org(lambda: org.accept_task(sid, task))
    try:
        root = _project_root(ctx)
        ctx.session.meta["deadcode_baseline"] = deadcode.baseline_snapshot(root)
        ctx.session.save()
    except Exception:
        pass
    return "accepted task %s (%s): %s" % (
        t["id"],
        t.get("role"),
        t.get("title", ""),
    ), False


def t_release_task(ctx, a):
    task = _need(a, "task")
    sid = ctx.session.id
    t = _org(lambda: org.release_task(sid, task))
    return "released task %s (%s): %s" % (
        t["id"],
        t.get("role"),
        t.get("title", ""),
    ), False


def t_finish_task(ctx, a):
    task = _need(a, "task")
    result = a.get("result", "")
    if not isinstance(result, str):
        raise ToolError("result must be text")

    def run(project):
        results = []
        for test in project.get("tests", []):
            text, err = t_bash(ctx, {"command": test["command"], "timeout": 600})
            results.append({"name": test["name"], "ok": not err, "output": text})
        # coverage + baseline gate (after tests pass)
        if results and all(r["ok"] for r in results):
            root = pathlib.Path(project.get("root") or ctx.root)
            baseline = (ctx.session.meta or {}).get("deadcode_baseline")
            dc = deadcode.check(root, baseline=baseline, **_deadcode_limits(ctx))
            if dc.get("problems"):
                results.append({"name": "deadcode", "ok": False, "output": deadcode.gate_message(dc, limit=40)})
            cov = deadcode.coverage_gate(root, project.get("tests") or [])
            if cov.get("problems"):
                msg = "untested functions: " + ", ".join(f"{p['file']}:{p['line']} {p['name']}" for p in cov["problems"][:40])
                results.append({"name": "coverage", "ok": False, "output": msg + "\nwrite unit tests for them"})
            for note in cov.get("skipped") or []:
                results.append({"name": "coverage", "ok": True, "output": "skipped: " + note})
            # mutation gate (configured or auto-detected) — surviving mutants = structured feedback
            try:
                from glance import mutation as _mutation
                mg = _mutation.mutation_gate(root, project)
            except Exception as e:
                mg = {"ok": True, "skipped": [f"mutation gate error: {e}"], "problems": [], "feedback": []}
            for note in mg.get("skipped") or []:
                results.append({"name": "mutation", "ok": True, "output": "skipped: " + note})
            if not mg.get("ok", True):
                lines = []
                for prob in mg.get("problems") or []:
                    lines.append(prob.get("what") or str(prob))
                for fb in mg.get("feedback") or []:
                    loc = f"{fb.get('file','')}:{fb.get('line','')}" if fb.get('file') else "(unknown)"
                    lines.append(f"surviving-mutant {loc} {fb.get('mutator','')}: {fb.get('message','')}".strip())
                    if fb.get('hint'):
                        lines.append(f"  hint: {fb['hint']}")
                results.append({"name": "mutation", "ok": False, "output": "\n".join(lines)[:4000] or "mutation gate failed"})
            # runtime UI geometry gate (configured). Deterministic: bounding boxes / overflow / clipping.
            ui_checks = project.get("ui_checks") or []
            if isinstance(ui_checks, dict):
                ui_checks = [ui_checks]
            for chk in ui_checks:
                if not isinstance(chk, dict):
                    continue
                url = chk.get("url")
                if not isinstance(url, str) or not url:
                    continue
                try:
                    from glance import ui_layout as _ui_layout
                    ur = _ui_layout.playwright_scan(url, viewports=chk.get("viewports"), settle_ms=int(chk.get("settle_ms", 500)), timeout=int(chk.get("timeout", 120)))
                except Exception as e:
                    ur = {"ok": True, "skipped": [f"ui layout gate error: {e}"], "findings": []}
                for note in ur.get("skipped") or []:
                    results.append({"name": "ui-layout", "ok": True, "output": "skipped: " + note})
                if ur.get("skipped"):
                    continue
                if not ur.get("ok", True):
                    from glance import ui_layout as _ui_layout
                    results.append({"name": "ui-layout", "ok": False, "output": _ui_layout.format_findings(ur)})
            # CVD/colorblind guard (configured semantic pairs). Deterministic.
            cvd_pairs = project.get("cvd_pairs") or project.get("color_pairs") or []
            if isinstance(cvd_pairs, list) and cvd_pairs:
                try:
                    from glance import colorblind as _cvd
                    cr = _cvd.check_pairs(cvd_pairs, threshold=float(project.get("cvd_threshold", 25.0)), lightness_threshold=float(project.get("cvd_lightness_threshold", 5.0)))
                except Exception as e:
                    cr = {"ok": True, "problems": [], "skipped": [str(e)]}
                if not cr.get("ok", True):
                    lines = []
                    for p in (cr.get("problems") or [])[:40]:
                        lines.append(f"[{p.get('kind')}] {p.get('name')}: {p.get('what')}")
                    results.append({"name": "cvd", "ok": False, "output": "\n".join(lines)[:4000]})
            # External visual/runtime guards (boxcheck/renderlint/gdviz/spriteproof/etc.) via config.
            visual_checks = project.get("visual_checks") or []
            if isinstance(visual_checks, dict):
                visual_checks = [visual_checks]
            for chk in visual_checks:
                if not isinstance(chk, dict):
                    continue
                try:
                    from glance import visual_checks as _visual
                    vr = _visual.run_visual_check(chk, cwd=str(root))
                except Exception as e:
                    vr = {"ok": True, "skipped": [f"visual check error: {e}"], "name": chk.get("name","visual-check")}
                for note in vr.get("skipped") or []:
                    results.append({"name": vr.get("name","visual-check"), "ok": True, "output": "skipped: " + note})
                if vr.get("skipped"):
                    continue
                if not vr.get("ok", True):
                    from glance import visual_checks as _visual
                    results.append({"name": vr.get("name","visual-check"), "ok": False, "output": _visual.format_visual_result(vr)})
            # Audio/SFX static checks (configured WAV files or globs).
            audio_checks = project.get("audio_checks") or []
            if isinstance(audio_checks, dict):
                audio_checks = [audio_checks]
            for chk in audio_checks:
                if not isinstance(chk, dict):
                    continue
                path = chk.get("path")
                if not isinstance(path, str) or not path:
                    continue
                try:
                    from glance import audio as _audio
                    ar = _audio.analyze_audio_file(root / path, loop=bool(chk.get("loop")), max_leading_silence_ms=float(chk.get("max_leading_silence_ms", 10.0)))
                except Exception as e:
                    ar = {"ok": True, "skipped": [f"audio check error: {e}"], "problems": []}
                for note in ar.get("skipped") or []:
                    results.append({"name": "audio", "ok": True, "output": "skipped: " + note})
                if ar.get("skipped"):
                    continue
                if not ar.get("ok", True):
                    lines = [f"[{p.get('kind')}] {p.get('file')}: {p.get('what')}" for p in (ar.get("problems") or [])[:40]]
                    results.append({"name": "audio", "ok": False, "output": "\n".join(lines)[:4000]})
        return results

    sid = ctx.session.id
    res = _org(lambda: org.finish_task(sid, task, result, run=run))
    if res["done"]:
        threading.Thread(target=agent.dispatch, daemon=True).start()
        return "task %s is done: %s" % (task, result), False
    failing = [x for x in res["tests"] if not x["ok"]]
    out = "\n".join("%s: %s" % (x["name"], x.get("output", "")) for x in failing)
    return (
        "task %s is not done: failing tests:\n%s\nfix the cause and call finish_task again"
        % (task, out)
    ), True


def t_message(ctx, a):
    text = _need(a, "text")
    to = a.get("to")
    sid = ctx.session.id
    to_agent = None
    if to is not None:
        to = _need(a, "to", "to must be a desk mate's title or id")
        to_agent = _desk_mate_id(sid, to)
        if to_agent is None:
            raise ToolError("no such desk mate: %s" % to)
    _org(lambda: org.send_message(sid, text, to_agent))
    return "message sent to your desk%s" % (" to %s" % to if to else ""), False


def t_create_task(ctx, a):
    role = _need(a, "role")
    title = _need(a, "title")
    text = a.get("text", "")
    if not isinstance(text, str):
        raise ToolError("text must be text")
    sid = ctx.session.id
    seat = org.seat_of(sid)
    if not seat:
        raise ToolError("you are not seated at a desk")
    project = org.project_of(sid)
    if not project:
        raise ToolError("your seat is not in a project")
    role_id = role
    roles = org.load()["roles"]
    if role not in roles:
        for rid, role_obj in roles.items():
            if role_obj.get("name") == role:
                role_id = rid
                break
        else:
            raise ToolError("no such role: %s" % role)
    t = _org(lambda: org.create_task(project["id"], role_id, title, text, by=sid))
    return "task %s created: %s" % (t["id"], t["title"]), False


def t_my_seat(ctx, a):
    return agent.org_brief(ctx.session.id), False


def t_approve(ctx, a):
    task = _need(a, "task")
    r = _org(lambda: org.approve_task(task, by=ctx.session.id))
    return "approved %s" % r.get("task", {}).get("id", task), False


def t_reject(ctx, a):
    task = _need(a, "task")
    reasons = a.get("reasons")
    if not isinstance(reasons, list):
        raise ToolError("reasons is required")
    r = _org(lambda: org.reject_task(task, reasons, by=ctx.session.id))
    return "rejected %s" % r.get("task", {}).get("id", task), False


def t_request_change(ctx, a):
    project = _need(a, "project")
    text = _need(a, "text")
    r = _org(lambda: org.request_change(ctx.session.id, project, text))
    tid = (r.get("request_task") or {}).get("id", "")
    return "change requested in %s%s" % (project, (": " + tid) if tid else ""), False


def t_suggest_description(ctx, a):
    text = _need(a, "text")
    why = _need(a, "why")
    project = org.project_of(ctx.session.id)
    if not project:
        raise ToolError("not seated in a project")
    sug = _org(lambda: org.suggest_description(project["id"], ctx.session.id, text, why))
    return "suggestion %s recorded" % sug.get("id"), False


def t_submit_draft(ctx, a):
    text = _need(a, "text")
    project_id = ctx.session.meta.get("draft_project")
    if not project_id:
        raise ToolError("not a draft session")
    draft = _org(lambda: org.add_draft(project_id, text))
    return "draft %s submitted" % draft.get("id"), False
