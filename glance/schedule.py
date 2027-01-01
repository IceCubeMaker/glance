import datetime
import re
import secrets
import threading
import time

TICK = 15
MISSED = 24 * 3600
MAX = 20
KINDS = ("daily", "weekly", "every", "once")
RULE = ("kind", "time", "days", "hours", "at", "on")


def _at(day, hhmm):
    h, m = map(int, hhmm.split(":"))
    return time.mktime((day.year, day.month, day.day, h, m, 0, 0, 0, -1))


def next_run(s, after):
    kind = s["kind"]
    if kind == "once":
        day, hhmm = s["at"].split("T")
        t = _at(datetime.date.fromisoformat(day), hhmm)
        return t if t > after else None
    if kind == "every":
        step = s["hours"] * 3600
        base = s.get("last") or s.get("since") or after
        return base + step * max(1, int((after - base) // step) + 1)
    today = datetime.date.fromtimestamp(after)
    for i in range(9):
        day = today + datetime.timedelta(days=i)
        if kind == "weekly" and day.weekday() not in s["days"]:
            continue
        t = _at(day, s["time"])
        if t > after:
            return t
    return None


def clean(items, old=(), now=None):
    now = now or time.time()
    if not isinstance(items, list) or len(items) > MAX:
        raise ValueError(f"schedules must be a list of at most {MAX}")
    before = {s["id"]: s for s in old}
    out = []
    for s in items:
        if not isinstance(s, dict):
            raise ValueError("each schedule must be an object")
        text = str(s.get("text") or "").strip()[:2000]
        kind = s.get("kind")
        if not text:
            raise ValueError("say what the agent should do")
        if kind not in KINDS:
            raise ValueError("kind must be one of " + ", ".join(KINDS))
        was = before.get(s["id"]) if isinstance(s.get("id"), str) else None
        was = was or {}
        new = {"id": was.get("id") or secrets.token_hex(4), "text": text, "kind": kind, "on": s.get("on") is not False}
        if kind in ("daily", "weekly"):
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(s.get("time") or "")):
                raise ValueError("time must be HH:MM")
            new["time"] = s["time"]
        if kind == "weekly":
            days = s.get("days")
            if not isinstance(days, list) or not days or any(type(d) is not int or not 0 <= d <= 6 for d in days):
                raise ValueError("choose at least one day")
            new["days"] = sorted(set(days))
        if kind == "every":
            hours = s.get("hours")
            if type(hours) is not int or not 1 <= hours <= 168:
                raise ValueError("hours must be a whole number from 1 to 168")
            new["hours"] = hours
        if kind == "once":
            at = str(s.get("at") or "")
            try:
                if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d", at):
                    raise ValueError
                datetime.datetime.fromisoformat(at)
            except ValueError:
                raise ValueError("choose a date and time")
            new["at"] = s["at"]
        if was.get("last"):
            new["last"] = was["last"]
        if was and all(was.get(k) == new.get(k) for k in RULE):
            for k in ("next", "since", "due"):
                if k in was:
                    new[k] = was[k]
        else:
            new["since"] = now
            if kind == "every":
                new.pop("last", None)
            new["next"] = next_run(new, now) if new["on"] else None
            if kind == "once" and new["on"] and new["next"] is None:
                raise ValueError("that time is in the past")
        out.append(new)
    return out


def tick(agents, now=None):
    now = now or time.time()
    for session, start in agents:
        for s in list(session.meta.get("schedules") or []):
            try:
                _one(session, s, start, now)
            except Exception as e:
                session.emit("error", detail=f"schedule failed: {type(e).__name__}: {e}")
                s["on"], s["next"] = False, None
                session.save_meta()


def _one(session, s, start, now):
    if not s.get("on"):
        return
    if s.get("next") and s["next"] <= now:
        late = now - s["next"]
        s["last"] = now if late <= MISSED else s.get("last")
        s["due"] = bool(s.get("due")) or late <= MISSED
        s["next"] = next_run(s, now)
        if s["kind"] == "once" and not s["due"]:
            s["on"] = False
        session.save_meta()
    if s.get("due") and start(s):
        s["due"] = False
        if s["kind"] == "once":
            s["on"] = False
        session.save_meta()


def run_forever():
    from glance import agent

    def loop():
        while True:
            try:
                tick([(s, (lambda sch, s=s: agent.run_schedule(s.id, sch))) for s in agent.agent_sessions() if s.meta.get("schedules")])
            except Exception as e:
                print(f"schedule: {type(e).__name__}: {e}", flush=True)
                time.sleep(TICK)
                continue
            time.sleep(TICK)

    threading.Thread(target=loop, daemon=True, name="glance-schedule").start()
