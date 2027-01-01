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
_SNAPS = {}
_DEV_LAST = {}
_snaps = _SNAPS
_dev_last = _DEV_LAST


def kind_of(path):
    if path.startswith("@"):
        return "device"
    return "folder" if os.path.isdir(path) else "file"


def clean(items, old=(), grants=(), now=None):
    from glance import tools
    if not isinstance(items, list):
        raise ValueError("triggers must be a list")
    if len(items) > MAX:
        raise ValueError(f"at most {MAX} connections per agent")
    before = {t.get("id"): t for t in old or []}
    out = []
    for t in items:
        if not isinstance(t, dict):
            raise ValueError("a trigger must be an object")
        path, text = t.get("path"), t.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("a trigger needs what the agent should do")
        if isinstance(path, str) and DEVICE_PATH.match(path):
            kind = "device"
        elif isinstance(path, str) and path.startswith("/"):
            p = pathlib.Path(os.path.normpath(path))
            if tools.is_hidden(p):
                raise ValueError(f"{p} is protected")
            if not p.exists():
                raise ValueError(f"{p} does not exist")
            norm = tools.normalize_grants(list(grants))
            if not any(tools.grant_for(candidate, norm) for candidate in (p, p.resolve())):
                raise ValueError(f"the agent cannot read {p}: give it access on the map first")
            path, kind = str(p), kind_of(str(p))
        else:
            raise ValueError("a trigger needs the full path of a file or folder, or a device")
        signal = t.get("signal") or SIGNALS[kind][0]
        if signal not in SIGNALS[kind]:
            raise ValueError(f"a {kind} emits {', '.join(SIGNALS[kind])}, not {signal}")
        prev = before.get(t.get("id")) or {}
        on = t.get("on", True) is not False
        out.append({
            "id": prev.get("id") or secrets.token_hex(3),
            "path": path,
            "signal": signal,
            "text": text.strip()[:2000],
            "on": on,
            "fired": list(prev.get("fired") or [])[-BURST:],
            "due": prev.get("due") if on else None,
        })
    return out


def device_online(path, memo):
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
                            if e.name in SKIP_DIRS:
                                continue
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
    files = sorted(p for p in set(old) | set(new) if old.get(p) != new.get(p))
    return [p for p in files if not any(q.startswith(p + "/") for q in files)]


def writers(paths, sessions, now, within=120):
    want, out = set(paths), {}
    for s in sessions:
        starts = {}
        for e in s.events[-400:]:
            phase, eid = e.get("phase"), e.get("id")
            if phase == "start" and e.get("kind") == "write":
                starts[eid] = e
            elif phase == "end" and eid in starts and not e.get("exit") and now - e.get("ts", 0) <= within:
                st = starts[eid]
                p = st.get("path") or (e.get("data") or {}).get("path")
                if p in want:
                    out[p] = s.id
    return out


def tick(sessions, start, now=None):
    now = now or time.time()
    memo = {}
    for s in sessions:
        for t in list(s.meta.get("triggers") or []):
            try:
                _one(s, t, sessions, start, now, memo)
            except Exception as e:
                s.emit("error", detail=f"trigger on {t.get('path')} failed: {type(e).__name__}: {e}")
                t["on"] = False
                s.save_meta()


def emitted(t, old, new):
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
        _SNAPS.pop(key, None)
        return
    if t["path"].startswith("@"):
        if now - _DEV_LAST.get(key, 0) >= DEVICE_TICK:
            _DEV_LAST[key] = now
            state = device_online(t["path"], memo if memo is not None else {})
            old = _SNAPS.get(key)
            if state is not None:
                _SNAPS[key] = {"online": state}
                if old is not None and old["online"] != state and t.get("signal") == ("online" if state else "offline"):
                    t["due"] = {"changed": [t["path"]], "by": None, "ts": now}
                    s.save_meta()
    else:
        new = scan(t["path"])
        old = _SNAPS.get(key)
        _SNAPS[key] = new
        if old is None:
            return
        changed = emitted(t, old, new)
        if changed:
            who = writers(changed, sessions, now)
            others = [p for p in changed if who.get(p) != s.id]
            if others:
                due = t.get("due") or {"changed": [], "by": None}
                due["changed"] = sorted(set(due["changed"]) | set(others))[:20]
                due["by"] = next((who[p] for p in others if p in who), None) or due.get("by")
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
        s.emit("error", detail=f"the trigger on {t['path']} fired {BURST} times in {BURST_WINDOW // 60} minutes and was switched off (agents triggering each other?). Switch it on again on the map.")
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
                print(f"triggers: {type(e).__name__}: {e}", flush=True)
            time.sleep(TICK)

    threading.Thread(target=loop, daemon=True, name="glance-triggers").start()
