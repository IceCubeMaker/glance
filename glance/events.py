import json
import os
import pathlib
import secrets
import threading
import time

TOOL_KINDS = ("explore", "write", "run", "rebuild", "download", "test", "review", "commit", "delegate")
KINDS = TOOL_KINDS + ("start", "say", "think", "plan", "wait-model", "ask", "gate", "error", "loop", "done", "access", "claim", "compact", "tasks", "continue", "trigger", "give")
_LOCK = threading.Lock()
_sessions = {}
_SESSIONS = _sessions


def state_dir():
    return pathlib.Path(os.environ.get("GLANCE_STATE") or os.path.expanduser("~/.local/state/glance"))


def _sessions_dir():
    return state_dir() / "sessions"


SESSIONS = _sessions_dir()


def _session_dir(sid):
    return _sessions_dir() / sid


class Session:
    def __init__(self, sid, meta=None):
        self.id = sid
        self.dir = _session_dir(sid)
        self.cond = threading.Condition()
        self.events = []
        self._next_id = 0
        mpath = self.dir / "meta.json"
        if meta is not None:
            self.dir.mkdir(parents=True, exist_ok=True)
            self.meta = dict(meta, id=sid, created=meta.get("created", time.time()))
            mpath.write_text(json.dumps(self.meta, indent=1))
        else:
            self.meta = json.loads(mpath.read_text()) if mpath.exists() else {"id": sid}
        epath = self.dir / "events.jsonl"
        if not epath.exists():
            return
        for line in epath.read_text().splitlines():
            if not line.strip():
                continue
            try:
                self.events.append(_clean(json.loads(line)))
            except ValueError as e:
                print(f"[events] bad event line: {e}", flush=True)

    def _meta_path(self):
        return self.dir / "meta.json"

    def save_meta(self):
        with self.cond:
            mpath = self._meta_path()
            tmp = mpath.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.meta, indent=1))
            tmp.replace(mpath)

    def new_id(self):
        with self.cond:
            self._next_id += 1
            return f"{secrets.token_hex(2)}-{self._next_id}"

    def emit(self, kind, phase=None, agent="main", **fields):
        if kind not in KINDS:
            raise ValueError(f"unknown event kind: {kind}")
        with self.cond:
            ev = {"seq": len(self.events) + 1, "ts": round(time.time(), 3), "session": self.id, "agent": agent, "kind": kind}
            if phase:
                ev["phase"] = phase
            ev.update((k, v) for k, v in fields.items() if v is not None)
            ev.setdefault("icon", kind)
            _clean(ev)
            with open(self.dir / "events.jsonl", "a") as f:
                f.write(json.dumps(ev) + "\n")
            self.events.append(ev)
            self.cond.notify_all()
            return ev

    def since(self, seq, timeout=15.0):
        with self.cond:
            if len(self.events) <= seq:
                self.cond.wait(timeout)
            return self.events[seq:]

    def open_events(self):
        ended = {e.get("id") for e in self.events if e.get("phase") == "end"}
        return [e for e in self.events if e.get("phase") == "start" and e.get("id") not in ended]


def _clean(ev):
    t = ev.get("target")
    if t is not None and not isinstance(t, str):
        ev["target"] = json.dumps(t)
    return ev


def create(meta, sid=None):
    sid = sid or time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    with _LOCK:
        s = Session(sid, meta)
        _sessions[sid] = s
        return s


def get(sid):
    if not sid or "/" in sid or sid.startswith("."):
        return None
    with _LOCK:
        s = _sessions.get(sid)
        if s is None:
            if not (_session_dir(sid) / "meta.json").exists():
                return None
            s = Session(sid)
            _sessions[sid] = s
        return s


def list_sessions():
    base = state_dir() / "sessions"
    if not base.is_dir():
        return []
    out = []
    for d in base.iterdir():
        m = d / "meta.json"
        if not m.exists():
            continue
        try:
            out.append(json.loads(m.read_text()))
        except ValueError as e:
            print(f"[events] bad meta.json in {d}: {e}", flush=True)
    return sorted(out, key=lambda m: m.get("created", 0), reverse=True)
