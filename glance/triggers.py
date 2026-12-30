"""File triggers: when a file or folder changes, an agent gets to work ("when docs/ changes, update the index").

Kept in the agent's meta["triggers"]: [{id, path, text, on, fired: [unix times], due}]. A watcher thread looks at
every trigger's path every TICK seconds (a folder: the files in it, up to MAX_FILES, skipping .git and build
folders). A change the agent made itself does not trigger it; a change another agent made is remembered as the
cause ("by"), so the map can draw it: that agent -> the file -> the agent it triggers. A trigger fires at most once
per COOLDOWN, and one that fires more than BURST times in BURST_WINDOW switches itself off (two agents triggering
each other for ever).
"""
import os
import pathlib
import secrets
import threading
import time

TICK = 3
MAX = 20
MAX_FILES = 3000
COOLDOWN = 30
BURST, BURST_WINDOW = 6, 600
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "target", "result", ".cache", "dist", "build"}
_snaps = {}   # (session id, trigger id) -> {path: mtime_ns}


def clean(items, old=(), grants=(), now=None):
    """The user's triggers, checked: a path the agent may read, a text; ids, history and switch kept."""
    from glance import tools
    if not isinstance(items, list):
        raise ValueError("triggers must be a list")
    if len(items) > MAX:
        raise ValueError("at most %d triggers" % MAX)
    before = {t.get("id"): t for t in old or []}
    out = []
    for t in items:
        if not isinstance(t, dict):
            raise ValueError("a trigger must be an object")
        path, text = t.get("path"), t.get("text")
        if not isinstance(path, str) or not path.startswith("/"):
            raise ValueError("a trigger needs the full path of a file or folder")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("a trigger needs what the agent should do")
        p = pathlib.Path(os.path.normpath(path))
        if tools.is_hidden(p):
            raise ValueError("%s is protected" % p)
        if not p.exists():
            raise ValueError("%s does not exist" % p)
        norm = tools.normalize_grants(list(grants))
        if not (tools.grant_for(p, norm) or tools.grant_for(p.resolve(), norm)):
            raise ValueError("the agent cannot read %s: give it access on the map first" % p)
        prev = before.get(t.get("id")) or {}
        out.append({"id": prev.get("id") or secrets.token_hex(3), "path": str(p), "text": text.strip()[:2000],
                    "on": t.get("on", True) is not False, "fired": list(prev.get("fired") or [])[-BURST:],
                    "due": prev.get("due") if t.get("on", True) is not False else None})
    return out


def scan(path):
    """{file: mtime_ns} for a file, or for the files in a folder (and the folder itself: a deleted file shows)."""
    out = {}
    try:
        st = os.stat(path)
    except OSError:
        return out
    out[path] = st.st_mtime_ns
    if not os.path.isdir(path):
        return out
    stack = [path]
    while stack and len(out) < MAX_FILES:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if len(out) >= MAX_FILES:
                        break
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if e.name not in SKIP_DIRS:
                                out[e.path] = e.stat(follow_symlinks=False).st_mtime_ns
                                stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            out[e.path] = e.stat(follow_symlinks=False).st_mtime_ns
                    except OSError:
                        pass
        except OSError:
            pass
    return out


def changes(old, new):
    """Files added, changed or removed (folders only when nothing inside them is named)."""
    files = sorted(p for p in set(old) | set(new) if old.get(p) != new.get(p))
    return [p for p in files if not any(q.startswith(p + "/") for q in files)]


def writers(paths, sessions, now, within=120):
    """{path: session id} of the agents that wrote these files lately (write events and moves/creations by commands)."""
    want, out = set(paths), {}
    for s in sessions:
        starts = {}
        for e in s.events[-400:]:
            if e.get("phase") == "start" and e.get("kind") == "write":
                starts[e.get("id")] = e
            elif e.get("phase") == "end" and e.get("id") in starts and not e.get("exit") and now - e.get("ts", 0) <= within:
                st = starts[e["id"]]
                p = st.get("path") or (e.get("data") or {}).get("path")
                if p in want:
                    out[p] = s.id
    return out


def tick(sessions, start, now=None):
    """Look at every trigger once. start(session, trigger, due) -> True when the agent began, False while it is busy."""
    now = now or time.time()
    for s in sessions:
        for t in list(s.meta.get("triggers") or []):
            try:
                _one(s, t, sessions, start, now)
            except Exception as e:   # a broken trigger must not stop the others
                s.emit("error", detail="trigger on %s failed: %s: %s" % (t.get("path"), type(e).__name__, e))
                t["on"] = False
                s.save_meta()


def _one(s, t, sessions, start, now):
    key = (s.id, t["id"])
    if not t.get("on"):
        _snaps.pop(key, None)
        return
    new = scan(t["path"])
    old = _snaps.get(key)
    _snaps[key] = new
    if old is None:   # first look (or glance restarted): nothing to compare with yet
        return
    changed = changes(old, new)
    if changed:
        who = writers(changed, sessions, now)
        others = [p for p in changed if who.get(p) != s.id]
        if others:   # its own edits do not wake it
            by = next((who[p] for p in others if p in who), None)
            due = t.get("due") or {"changed": [], "by": None}
            due["changed"] = sorted(set(due["changed"]) | set(others))[:20]
            due["by"] = by or due.get("by")
            due["ts"] = now
            t["due"] = due
            s.save_meta()
    if not t.get("due"):
        return
    fired = [x for x in t.get("fired") or [] if now - x <= BURST_WINDOW]
    if fired and now - fired[-1] < COOLDOWN:
        return
    if len(fired) >= BURST:
        t["on"], t["due"] = False, None
        s.save_meta()
        s.emit("error", detail="the trigger on %s fired %d times in %d minutes and was switched off (agents triggering each "
                               "other?). Switch it on again on the map." % (t["path"], BURST, BURST_WINDOW // 60))
        return
    due = t["due"]
    if start(s, t, due):
        t["fired"] = (fired + [now])[-BURST:]
        t["due"] = None
        s.save_meta()
        s.emit("trigger", icon="trigger", target=t["path"], detail=t["text"],
               data={"id": t["id"], "changed": due["changed"], "by": due.get("by")})


def run_forever():
    from glance import agent

    def loop():
        while True:
            try:
                tick(agent.agent_sessions(), lambda s, t, due: agent.run_trigger(s.id, t, due))
            except Exception as e:
                print("triggers: %s: %s" % (type(e).__name__, e), flush=True)
            time.sleep(TICK)
    threading.Thread(target=loop, daemon=True, name="glance-triggers").start()
