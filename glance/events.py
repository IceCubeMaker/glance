"""Event log: the one contract between the agent engine and the views.

Every session is a directory under $GLANCE_STATE/sessions/<id>/ with meta.json and
events.jsonl (one JSON object per line). Events are only ever appended.

Event fields:
  seq      1, 2, 3 ... per session
  ts       unix seconds (float)
  session  session id
  agent    "main" or a subagent id
  kind     see KINDS
  phase    "start" | "end" for paired events (tools, waits, asks, gates), absent otherwise
  id       pairs a start with its end
  icon     sprite name (usually == kind; "write-new" for created files)
  target   file path or command
  detail   free text (question, model message, reason ...)
  exit     exit code on tool "end" events
  data     kind-specific extras (diff, adds/dels, passed/failed, steps, output ...)
"""
import json
import os
import pathlib
import secrets
import threading
import time

TOOL_KINDS = ("explore", "write", "run", "rebuild", "download", "test", "review", "commit", "delegate")
KINDS = TOOL_KINDS + ("start", "say", "think", "plan", "wait-model", "ask", "gate", "error", "loop", "done", "access", "claim", "compact", "tasks", "continue", "trigger", "give")


def state_dir():
    return pathlib.Path(os.environ.get("GLANCE_STATE") or os.path.expanduser("~/.local/state/glance"))


class Session:
    def __init__(self, sid, meta=None):
        self.id = sid
        self.dir = state_dir() / "sessions" / sid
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
        if epath.exists():
            for line in epath.read_text().splitlines():
                if line.strip():
                    try:
                        self.events.append(_clean(json.loads(line)))
                    except ValueError as e:
                        msg = f"[events] bad event line: {e}"
                        print(msg, flush=True)

    def save_meta(self):
        with self.cond:
            tmp = self.dir / "meta.json.tmp"
            tmp.write_text(json.dumps(self.meta, indent=1))
            tmp.replace(self.dir / "meta.json")

    def new_id(self):
        with self.cond:
            self._next_id += 1
            return "%s-%d" % (secrets.token_hex(2), self._next_id)

    def emit(self, kind, phase=None, agent="main", **fields):
        if kind not in KINDS:
            raise ValueError("unknown event kind: %s" % kind)
        with self.cond:
            ev = {"seq": len(self.events) + 1, "ts": round(time.time(), 3), "session": self.id,
                  "agent": agent, "kind": kind}
            if phase:
                ev["phase"] = phase
            ev.update({k: v for k, v in fields.items() if v is not None})
            ev.setdefault("icon", kind)
            _clean(ev)
            with open(self.dir / "events.jsonl", "a") as f:
                f.write(json.dumps(ev) + "\n")
            self.events.append(ev)
            self.cond.notify_all()
            return ev

    def since(self, seq, timeout=15.0):
        """Events with seq > `seq`; blocks up to `timeout` seconds if there are none yet."""
        with self.cond:
            if len(self.events) <= seq:
                self.cond.wait(timeout)
            return self.events[seq:]

    def open_events(self):
        """Paired events that started but have not ended yet."""
        ended = {e.get("id") for e in self.events if e.get("phase") == "end"}
        return [e for e in self.events if e.get("phase") == "start" and e.get("id") not in ended]


def _session_state():
    try:
        return _session_state.lock, _session_state.sessions
    except AttributeError:
        _session_state.lock = threading.Lock()
        _session_state.sessions = {}
        return _session_state.lock, _session_state.sessions


def create(meta, sid=None):
    sid = sid or time.strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)
    lock, sessions = _session_state()
    with lock:
        s = Session(sid, meta)
        sessions[sid] = s
        return s


def _clean(ev):
    """A target is always text: a weak model can pass anything as a tool argument (seen: the schema itself,
    {"type": "string"}, as a path), and every view reads targets as strings."""
    t = ev.get("target")
    if t is not None and not isinstance(t, str):
        ev["target"] = json.dumps(t)
    return ev


def get(sid):
    if not sid or "/" in sid or sid.startswith("."):
        return None
    lock, sessions = _session_state()
    with lock:
        if sid not in sessions:
            if not (state_dir() / "sessions" / sid / "meta.json").exists():
                return None
            sessions[sid] = Session(sid)
        return sessions[sid]


def list_sessions():
    base = state_dir() / "sessions"
    out = []
    if base.is_dir():
        for d in base.iterdir():
            m = d / "meta.json"
            if m.exists():
                try:
                    out.append(json.loads(m.read_text()))
                except ValueError as e:
                    msg = f"[events] bad meta.json in {d}: {e}"
                    print(msg, flush=True)
    return sorted(out, key=lambda m: m.get("created", 0), reverse=True)
