"""Signals, like Godot's: everything on the map emits signals, and agents connect to them with a task.

A file emits "changed" and "deleted"; a folder "changed" (anything in it), "file_added" and "file_removed"; a device
or server (@/devices/…, @/servers/…) "online" and "offline". A connection is kept in the receiving agent's
meta["triggers"]: [{id, path (the emitter), signal, text (the task), on, fired: [unix times], due}]; when its signal is
emitted the agent gets the task. A watcher thread looks every TICK seconds (devices every DEVICE_TICK); a folder means
the files in it, up to MAX_FILES, skipping .git and build folders. A change the agent made itself does not wake it; a
change another agent made is remembered as the cause ("by"), so the map can draw it: that agent -> the file -> the
agent it wakes. A connection fires at most once per COOLDOWN; one that fires more than BURST times in BURST_WINDOW
switches itself off (two agents waking each other for ever). (Before signals, every trigger was "changed".)
"""
import os
import pathlib
import re
import secrets
import threading
import time

TICK = 3
MAX = 20
MAX_FILES = 3000
COOLDOWN = 30
BURST, BURST_WINDOW = 6, 600
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "target", "result", ".cache", "dist", "build"}
SIGNALS = {"file": ("changed", "deleted"), "folder": ("changed", "file_added", "file_removed"), "device": ("online", "offline")}
DEVICE_TICK = 15
DEVICE_PATH = re.compile(r"^@/(devices/[a-z]+|servers)/[^/]+$")
def _snaps():
    """(session id, trigger id) -> {path: mtime_ns}, or {"online": bool} for a device."""
    try:
        return _snaps.data
    except AttributeError:
        _snaps.data = {}
        return _snaps.data


def kind_of(path):
    """What emits: "device" (@/devices/…, @/servers/…), "folder" or "file"."""
    if path.startswith("@"):
        return "device"
    return "folder" if os.path.isdir(path) else "file"


def clean(items, old=(), grants=(), now=None):
    """The agent's connections, checked: an emitter (a path it may read, or a device), one of its signals, a task;
    ids, history and switch kept."""
    from glance import tools
    if not isinstance(items, list):
        raise ValueError("triggers must be a list")
    if len(items) > MAX:
        raise ValueError("at most %d connections per agent" % MAX)
    before = {t.get("id"): t for t in old or []}
    out = []
    for t in items:
        if not isinstance(t, dict):
            raise ValueError("a trigger must be an object")
        path, text = t.get("path"), t.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("a trigger needs what the agent should do")
        path_is_str = isinstance(path, str)
        if path_is_str and DEVICE_PATH.match(path):
            kind = "device"
        elif path_is_str and path.startswith("/"):
            p = pathlib.Path(os.path.normpath(path))
            if tools.is_hidden(p):
                raise ValueError("%s is protected" % p)
            if not p.exists():
                raise ValueError("%s does not exist" % p)
            norm = tools.normalize_grants(list(grants))
            candidates = (p, p.resolve())
            if not any(tools.grant_for(candidate, norm) for candidate in candidates):
                raise ValueError("the agent cannot read %s: give it access on the map first" % p)
            path, kind = str(p), kind_of(str(p))
        else:
            raise ValueError("a trigger needs the full path of a file or folder, or a device")
        signal = t.get("signal") or SIGNALS[kind][0]
        if signal not in SIGNALS[kind]:
            raise ValueError("a %s emits %s, not %s" % (kind, ", ".join(SIGNALS[kind]), signal))
        prev = before.get(t.get("id")) or {}
        out.append({"id": prev.get("id") or secrets.token_hex(3), "path": path, "signal": signal, "text": text.strip()[:2000],
                    "on": t.get("on", True) is not False, "fired": list(prev.get("fired") or [])[-BURST:],
                    "due": prev.get("due") if t.get("on", True) is not False else None})
    return out


def device_online(path, memo):
    """Whether the device at @/devices/<kind>/<name> or @/servers/<name> is online now (None: not listed)."""
    from glance import world
    parent, name = path.rsplit("/", 1)
    if parent not in memo:
        try:
            memo[parent] = {e["name"]: e["device"]["online"] for e in world.list_world(parent)["entries"] if e.get("device")}
        except Exception:
            memo[parent] = None
    listing = memo[parent]
    return None if listing is None else listing.get(name, False)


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
    full = len(out) >= MAX_FILES
    while stack and not full:
        d = stack.pop()
        try:
            with os.scandir(d) as it:
                for e in it:
                    if full:
                        break
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if e.name not in SKIP_DIRS:
                                out[e.path] = e.stat(follow_symlinks=False).st_mtime_ns
                                stack.append(e.path)
                        elif e.is_file(follow_symlinks=False):
                            out[e.path] = e.stat(follow_symlinks=False).st_mtime_ns
                        full = len(out) >= MAX_FILES
                    except OSError as err:
                        _ = err  # skip entries that disappear or are unreadable
        except OSError as err:
            _ = err  # skip folders that disappear or are unreadable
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
            phase = e.get("phase")
            eid = e.get("id")
            if phase == "start" and e.get("kind") == "write":
                starts[eid] = e
            elif phase == "end" and eid in starts and not e.get("exit") and now - e.get("ts", 0) <= within:
                st = starts[eid]
                p = st.get("path") or (e.get("data") or {}).get("path")
                if p in want:
                    out[p] = s.id
    return out


def tick(sessions, start, now=None):
    """Look at every trigger once. start(session, trigger, due) -> True when the agent began, False while it is busy."""
    now = now or time.time()
    memo = {}   # device listings, read once per look
    for s in sessions:
        for t in list(s.meta.get("triggers") or []):
            try:
                _one(s, t, sessions, start, now, memo)
            except Exception as e:   # a broken trigger must not stop the others
                s.emit("error", detail="trigger on %s failed: %s: %s" % (t.get("path"), type(e).__name__, e))
                t["on"] = False
                s.save_meta()


def _dev_last():
    """(session id, trigger id) -> when its device was last looked at."""
    try:
        return _dev_last.data
    except AttributeError:
        _dev_last.data = {}
        return _dev_last.data


def emitted(t, old, new):
    """The paths behind the signal `t` listens to, between two looks at its emitter ([] = not emitted)."""
    sig = t.get("signal") or "changed"
    if sig == "changed":
        return changes(old, new)
    if sig == "deleted":
        return [t["path"]] if t["path"] in old and t["path"] not in new else []
    if sig == "file_added":
        return sorted(p for p in new if p not in old)
    if sig == "file_removed":
        return sorted(p for p in old if p not in new)
    return []


def _one(s, t, sessions, start, now, memo=None):
    key = (s.id, t["id"])
    if not t.get("on"):
        _snaps().pop(key, None)
        return
    if t["path"].startswith("@"):   # a device: online / offline
        if now - _dev_last().get(key, 0) >= DEVICE_TICK:
            _dev_last()[key] = now
            state = device_online(t["path"], memo if memo is not None else {})
            old = _snaps().get(key)
            if state is not None:
                _snaps()[key] = {"online": state}
                if old is not None and old["online"] != state and t.get("signal") == ("online" if state else "offline"):
                    t["due"] = {"changed": [t["path"]], "by": None, "ts": now}
                    s.save_meta()
    else:
        new = scan(t["path"])
        old = _snaps().get(key)
        _snaps()[key] = new
        if old is None:   # first look (or glance restarted): nothing to compare with yet
            return
        changed = emitted(t, old, new)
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
               data={"id": t["id"], "signal": t.get("signal") or "changed", "changed": due["changed"], "by": due.get("by")})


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
