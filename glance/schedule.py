"""Agents that start by themselves: each agent has a list of schedules in its meta.

A schedule: {id, text, on, kind, next, last, due} plus, by kind,
  daily   time "HH:MM"
  weekly  time, days [0-6] (0 = Monday)
  every   hours 1-168
  once    at "YYYY-MM-DDTHH:MM"
Local time. next/last are unix times; due = its time came while the agent was working (it runs once when idle).
One thread (started by server.main) looks every TICK seconds.
"""
import datetime
import re
import secrets
import threading
import time

TICK = 15
MISSED = 24 * 3600   # glance was off: a run missed no longer ago than this still happens, once
MAX = 20
KINDS = ("daily", "weekly", "every", "once")


def _at(day, hhmm):
    """Unix time of a local wall-clock time; a time the clock skips (summer time) becomes the moment after the jump."""
    h, m = map(int, hhmm.split(":"))
    return time.mktime((day.year, day.month, day.day, h, m, 0, 0, 0, -1))


def next_run(s, after):
    """The next unix time this schedule is due after `after`, or None."""
    kind = s["kind"]
    if kind == "once":
        day, hhmm = s["at"].split("T")
        t = _at(datetime.date.fromisoformat(day), hhmm)
        return t if t > after else None
    if kind == "every":
        step, base = s["hours"] * 3600, s.get("last") or s.get("since") or after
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
    """Validated schedules from the page; ids and the last run are kept from `old`. ValueError says what is wrong."""
    now = now or time.time()
    if not isinstance(items, list) or len(items) > MAX:
        raise ValueError("schedules must be a list of at most %d" % MAX)
    before, out = {s["id"]: s for s in old}, []
    for s in items:
        if not isinstance(s, dict):
            raise ValueError("each schedule must be an object")
        text, kind = str(s.get("text") or "").strip()[:2000], s.get("kind")
        if not text:
            raise ValueError("say what the agent should do")
        if kind not in KINDS:
            raise ValueError("kind must be one of " + ", ".join(KINDS))
        was = (before.get(s["id"]) if isinstance(s.get("id"), str) else None) or {}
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
            if type(s.get("hours")) is not int or not 1 <= s["hours"] <= 168:
                raise ValueError("hours must be a whole number from 1 to 168")
            new["hours"] = s["hours"]
        if kind == "once":
            try:
                if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d", str(s.get("at"))):
                    raise ValueError
                datetime.datetime.fromisoformat(s["at"])
            except ValueError:
                raise ValueError("choose a date and time")
        if kind == "once":
            new["at"] = s["at"]
        if was.get("last"):
            new["last"] = was["last"]
        rule = ("kind", "time", "days", "hours", "at", "on")
        if was and all(was.get(k) == new.get(k) for k in rule):   # only the text changed (or nothing): its time stays
            for k in ("next", "since", "due"):
                if k in was:
                    new[k] = was[k]
        else:
            new["since"] = now
            if kind == "every":
                new.pop("last", None)   # a new rhythm counts from now
            new["next"] = next_run(new, now) if new["on"] else None
            if kind == "once" and new["on"] and new["next"] is None:
                raise ValueError("that time is in the past")
        out.append(new)
    return out


def tick(agents, now=None):
    """Start what is due. `agents`: (session, start) pairs; start(schedule) -> True when the run began, else it is busy."""
    now = now or time.time()
    for session, start in agents:
        for s in list(session.meta.get("schedules") or []):
            try:
                _one(session, s, start, now)
            except Exception as e:   # a broken schedule must not stop the others
                session.emit("error", detail="schedule failed: %s: %s" % (type(e).__name__, e))
                s["on"], s["next"] = False, None
                session.save_meta()


def _one(session, s, start, now):
    if not s.get("on"):
        return
    if s.get("next") and s["next"] <= now:
        late = now - s["next"]
        # saved before the run starts: a crash cannot repeat it for ever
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
                tick([(s, lambda sch, s=s: agent.run_schedule(s.id, sch)) for s in agent.agent_sessions() if s.meta.get("schedules")])
            except Exception as e:
                print("schedule: %s: %s" % (type(e).__name__, e), flush=True)
                time.sleep(TICK)
                continue
            time.sleep(TICK)
    threading.Thread(target=loop, daemon=True, name="glance-schedule").start()
