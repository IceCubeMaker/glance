"""How an agent keeps going: rounds of work, and the queue of things it needs from the user.

A turn (started by a message, a schedule or a restart) is a loop of rounds; a round is one run of the engine until it
ends its message. The turn goes on until no task is open. What needs the user (a one-way command, access, a question)
is queued: the agent is told so at once and works on. Only when nothing else is left does it wait, and then it gets
all answers together.

Rounds is mixed into agent.Runner, which gives it: session, lock, busy, stopping, _round(text) -> (final text, status).
status: "ok", "limit" (step limit), "stopped", "error", or ("wait", unix time or None) for a usage limit.
"""
import json
import threading
import time

ANSWER_QUIET = 20            # after an answer, wait this long for more before going on
RETRY_WAITS = (10, 30, 90)   # after an engine error, then the user is asked
LIMIT_WAITS = (900, 1800, 3600)   # a usage limit without a known end
IDLE_ROUNDS, STALE_ROUNDS = 3, 12   # rounds without any progress / without a task moving, then the user is asked
# working alone it never gives up while tasks are open: stuck again and again, it rests longer between tries
STUCK_WAITS = (0, 60, 300, 900)
ERROR_WAIT_ALONE = 300
STUCK_NUDGE = ("[glance] No progress for several rounds. Do not stop while tasks are open: pick the open task you can move "
               "forward now (another one if this one is blocked) and take a concrete step (write, run, test). If a task "
               "really cannot be done, mark it done and say in your summary what is missing.\n")
MAX_RESUMES = 3              # restarts of glance in a row without a finished round
REST_AFTER = 120             # a wait longer than this frees the engine's process
OPEN = ("todo", "doing", "redo")
WORK_KINDS = ("write", "run", "rebuild", "download", "test", "commit", "review", "delegate")

ALONE = ("The user set you to work alone: nobody answers. Decide yourself, find a way that does not need this, and note "
         "your assumption or what stays open in your final summary.")
KEEP, FINISHED, STOP, RETRY = "Keep going", "It's finished", "Stop", "Try again"


def clip(text, n):
    text = str(text or "")
    return text if len(text) <= n else text[:n] + "…"


class Rounds:
    def init_rounds(self):
        self.wake = threading.Event()   # an answer or Stop arrived
        self.waiting_user = False       # nothing left to do without the user
        self.wait_called = False
        self.turn_key = None

    def alone(self):
        return bool(self.session.meta.get("no_questions"))

    # ---------- requests to the user ----------
    def requests(self):
        return self.session.meta.setdefault("requests", [])

    def open_requests(self):
        return [q for q in self.requests() if q["state"] == "open"]

    def gate(self, agent_id, kind, fields):
        """What the user says about this: {"decision"} / {"answer"} when they already answered it in this turn,
        else {"queued": number} after putting it in the queue. Never waits. An approval is used up by one call."""
        data = fields.get("data") or {}
        key = json.dumps([kind, fields.get("target"), fields.get("detail") if kind == "ask" else None, data.get("cwd"), data.get("mode")])
        with self.lock:
            if self.stopping:
                return {"decision": "deny", "stopped": True}
            if self.alone():   # before stored answers: an approval not used yet ends with the switch to working alone
                self._refused(agent_id, kind, fields)
                return {"decision": "deny", "alone": True}
            for q in reversed(self.requests()):
                if q["key"] != key:
                    continue
                if q["state"] == "open":
                    return {"queued": q["n"]}
                if q.get("turn") != self.turn_key or q.get("used"):
                    break
                q["delivered"] = True
                if q["payload"].get("decision") == "approve":
                    q["used"] = True
                self.session.save_meta()
                return dict(q["payload"])
            return {"queued": self._open(agent_id, kind, fields, key)["n"]}

    def _refused(self, agent_id, kind, fields):
        """Working alone: refused without asking, but kept in the log so the user can see it."""
        eid = self.session.new_id()
        self.session.emit(kind, "start", agent=agent_id, id=eid, **fields)
        self.session.emit(kind, "end", agent=agent_id, id=eid, data={"decision": "deny", "auto": True})

    def _open(self, agent_id, kind, fields, key, harness=False):
        meta = self.session.meta
        meta["request_n"] = n = meta.get("request_n", 0) + 1
        q = {"id": self.session.new_id(), "n": n, "key": key, "kind": kind, "agent": agent_id, "target": fields.get("target"),
             "detail": fields.get("detail"), "data": fields.get("data") or {}, "state": "open", "turn": self.turn_key}
        if harness:
            q["harness"] = True
        meta["requests"] = [x for x in self.requests() if x["state"] == "open" or x.get("turn") == self.turn_key][-200:] + [q]
        self.session.save_meta()
        self.session.emit(kind, "start", agent=agent_id, id=q["id"], **{k: v for k, v in fields.items() if v is not None})
        return q

    def _settle(self, q, payload, **extra):
        """Close one open request (self.lock held)."""
        q.update(state="answered", payload=payload, at=time.time())
        self.session.save_meta()
        data = {k: payload[k] for k in ("decision", "answer", "mode") if payload.get(k) is not None}
        self.session.emit(q["kind"], "end", agent=q["agent"], id=q["id"], data=dict(data, **extra))
        self.wake.set()

    def answer(self, ev, payload):
        """The user's answer from the page. False when this request is not open here; ValueError when the access
        they chose cannot be given (the request stays open)."""
        with self.lock:
            q = next((q for q in self.open_requests() if q["id"] == ev["id"]), None)
        if q is None:
            return False
        if q["kind"] == "ask":
            clean = {"answer": str(payload.get("answer") or "")}
        else:
            clean = {"decision": "approve" if payload.get("decision") == "approve" else "deny"}
            if q["data"].get("request") == "access" and clean["decision"] == "approve":
                clean["mode"] = payload.get("mode")
        if clean.get("mode"):
            if not self.settle_access(q, clean):
                return False
        else:
            with self.lock:
                if q["state"] != "open":
                    return False
                self._settle(q, clean)
        with self.lock:
            busy = self.busy
        if not busy and self.open_tasks():
            self.begin(self.take_answers() + self.go_on())
        return True

    def close_requests(self, **extra):
        """Nobody waits for these any more: Stop, the end of the turn, or the switch to working alone."""
        with self.lock:
            for q in self.open_requests():
                self._settle(q, {"answer": ALONE} if q["kind"] == "ask" and self.alone() else {"decision": "deny"}, **extra)

    def has_answers(self):
        return any(q["state"] == "answered" and not q.get("delivered") and not q.get("harness") for q in self.requests())

    def take_answers(self):
        """The answers the agent has not seen yet, as text ("" when there are none)."""
        lines = []
        with self.lock:
            for q in self.requests():
                if q["state"] != "answered" or q.get("delivered") or q.get("harness"):
                    continue
                q["delivered"] = True
                p, what = q["payload"], clip(q["target"] or q["detail"], 500)
                if q["kind"] == "ask":
                    text = "the user answered: %s" % p["answer"] if p.get("answer") else "the user did not answer"
                elif p["decision"] != "approve":
                    text = "denied. Do not work around it; do what you can without it"
                elif q["data"].get("request") == "access":
                    text = "granted, you now have %s access" % ("read+write" if p.get("mode") == "rw" else "read-only")
                else:
                    text = "approved. Run it again now, exactly the same (this approval is for one run)"
                lines.append("Request %d (%s): %s." % (q["n"], what, text))
            if lines:
                self.session.save_meta()
        return "[glance] The user answered:\n" + "\n".join(lines) + "\n\n" if lines else ""

    def wait_for_user(self):
        """The wait_for_user tool: answers that are in, or "end your message" (nothing hangs while the user is away)."""
        got = self.take_answers()
        if got:
            return got
        if not self.open_requests():
            return "nothing is waiting for the user: go on with your tasks, or finish."
        self.wait_called = True
        return "End your message now. You are continued as soon as the user has answered."

    # ---------- tasks ----------
    def open_tasks(self):
        return [(i + 1, t) for i, t in enumerate(self.session.meta.get("tasks") or []) if t.get("state") in OPEN]

    def _finish_tasks(self):
        for _, t in self.open_tasks():
            t["state"] = "review"
        self._tasks_changed("user")

    def _tasks_changed(self, by):
        meta = self.session.meta
        self.session.save_meta()
        self.session.emit("tasks", data={"identity": meta.get("identity", ""), "tasks": meta.get("tasks", []), "by": by})

    def _gate_agent_id(self):
        try:
            from glance import org as _org
            if _org.seat_of(self.session.id):
                return self.session.id
        except Exception:
            pass
        return "main"

    def _gate_project(self):
        try:
            from glance import org as _org
            ag = self._gate_agent_id()
            if ag != "main":
                return _org.project_of(ag)
            meta = self.session.meta or {}
            pid = meta.get("project")
            if pid:
                _org.load()
                return _org._org.get("projects", {}).get(pid)
        except Exception:
            pass
        return None

    def _gate_root(self):
        proj = self._gate_project()
        if isinstance(proj, dict) and proj.get("root"):
            return proj.get("root")
        return str(getattr(self, "root", "") or "")

    def _gate_problems(self):
        from glance import deadcode
        root = self._gate_root()
        if not root:
            return []
        try:
            res = deadcode.check(root)
        except Exception:
            return []
        probs = res.get("problems") or []
        ag = self._gate_agent_id()
        try:
            from glance import org as _org
            if _org.seat_of(ag):
                role = deadcode.org_role_of(ag)
                if role is None:
                    return probs
                layer = deadcode.layer_for_role(role)
                return [p for p in probs if deadcode.problem_layer(p) == layer]
        except Exception:
            pass
        return probs

    def _gate_problem_key(self, p):
        return (p.get("file"), p.get("line"), p.get("kind"), p.get("name"), p.get("message") or p.get("what"))

    def _gate_format(self, probs, limit=40):
        lines = []
        for p in probs[:limit]:
            rel = p.get("file") or "?"
            line = p.get("line")
            kind = p.get("kind") or "problem"
            name = p.get("name") or ""
            msg = p.get("message") or p.get("what") or ""
            loc = f"{rel}:{line}" if line else rel
            lines.append(f"- {loc} [{kind}] {name}: {msg}".rstrip())
        if len(probs) > limit:
            lines.append(f"... and {len(probs)-limit} more")
        return "\n".join(lines)

    def _gate_continuation(self):
        if not hasattr(self, "_gate_stuck_counts"):
            self._gate_stuck_counts = {}
        probs = self._gate_problems()
        if not probs:
            self._gate_stuck_counts = {}
            self._gate_prev_keys = None
            return None
        probs = sorted(probs, key=self._gate_problem_key)
        prev = getattr(self, "_gate_prev_keys", None)
        cur_keys = [self._gate_problem_key(p) for p in probs]
        cur_set = set(cur_keys)
        for k in list(self._gate_stuck_counts.keys()):
            if k not in cur_set:
                del self._gate_stuck_counts[k]
        if prev is not None:
            prev_set = set(prev)
            for k in cur_keys:
                if k in prev_set:
                    self._gate_stuck_counts[k] = self._gate_stuck_counts.get(k, 0) + 1
                else:
                    self._gate_stuck_counts[k] = 0
        else:
            for k in cur_keys:
                self._gate_stuck_counts.setdefault(k, 0)
        self._gate_prev_keys = cur_keys
        stuck = [p for p in probs if self._gate_stuck_counts.get(self._gate_problem_key(p), 0) >= 3]
        live = [p for p in probs if self._gate_stuck_counts.get(self._gate_problem_key(p), 0) < 3]
        if not live:
            msg = "[glance] Stuck: the same gate problems remain after 3 identical continuations.\nStuck problems (set aside, you are stuck on these):\n" + self._gate_format(stuck)
            return {"stop": True, "text": msg, "stuck": stuck, "live": []}
        msg = "[glance] You cannot stop yet: fix these first:\n" + self._gate_format(live)
        if stuck:
            msg += "\n\nStuck problems (set aside, you are stuck on these):\n" + self._gate_format(stuck)
        return {"stop": False, "text": msg, "stuck": stuck, "live": live}

    def go_on(self):
        lines = "\n".join("%d. [%s] %s" % (n, t["state"], clip(t.get("text"), 300)) for n, t in self.open_tasks())
        how = ("Nobody answers questions: decide yourself." if self.alone() else
               "If you need the user, use ask_user or request_access and work on what does not depend on it; when nothing else is left, call wait_for_user.")
        return ("[glance] These tasks are not finished:\n%s\nGo on with them. If one is finished, mark it done with the tasks tool now. %s" % (lines, how))

    # ---------- the turn ----------
    def begin(self, text, resumes=0, waiting=False, until=None):
        """Start a turn. True, or the reason it cannot start."""
        with self.lock:
            if self.busy:
                return "the agent is still working"
            self.busy, self.stopping, self.waiting_user = True, False, False
            self.wake.clear()
            old = self.session.meta.get("running") or {}
            self.turn_key = old["turn"] if resumes and old.get("turn") else self.session.new_id()
            self.session.meta["running"] = {"prompt": text[:20000], "resumes": resumes, "turn": self.turn_key}
            self.session.save_meta()
        threading.Thread(target=self._turn, args=(text, waiting, until), daemon=True).start()
        return True

    def _turn(self, text, waiting=False, until=None):
        final, ok = "", False
        try:
            if self.session.events and self.session.events[-1]["kind"] == "done":
                self.session.emit("start", data=dict({k: v for k, v in self.session.meta.items() if k not in ("requests", "running")}, prompt=text))
            final, ok = self._rounds(text, waiting, until)
        except Exception as e:  # keep the session usable
            if not self.stopping:
                self.session.emit("error", detail="harness error: %s: %s" % (type(e).__name__, e))
        finally:
            self.close_requests(**({} if self.stopping else {"withdrawn": True}))
            # idle and "done" become visible together, so a say right after done is never refused
            with self.lock:
                self.busy = self.waiting_user = False
                self.session.meta.pop("running", None)
                self.session.meta.pop("deadline", None)   # a time limit is for one stint of work
                if self.stopping and getattr(self, "times_up", False):
                    final, ok = "time is up: stopped after the time it was given", True
                elif self.stopping:
                    final, ok = "stopped by the user", False
                self.times_up = False
                try:
                    self.session.save_meta()
                except OSError:
                    pass   # its folder is gone
                self.session.emit("done", detail=final or None, exit=0 if ok else 1)

    def _note_running(self, **kw):
        with self.lock:
            run = self.session.meta.get("running")
            if run is not None:
                run.update(kw)
                self.session.save_meta()

    def _mark(self):
        """What counts as progress: (tasks and access, successful work, requests made)."""
        meta = self.session.meta
        tasks = [[t.get("state"), [s.get("state") for s in t.get("subtasks") or []]] for t in meta.get("tasks") or []]
        starts = {e.get("id"): e for e in self.session.events if e.get("phase") == "start" and e["kind"] in WORK_KINDS}
        done = [(starts[e["id"]]["kind"], starts[e["id"]].get("target"), e.get("seq") if starts[e["id"]]["kind"] == "write" else 0)
                for e in self.session.events if e.get("phase") == "end" and e.get("id") in starts and not e.get("exit")]
        return json.dumps([tasks, meta.get("grants")]), len(set(done)), meta.get("request_n", 0)

    def _rounds(self, text, waiting, until):
        idle = stale = fails = limits = only_asked = stuck = 0
        final = ""
        if until and not self._pause(until, "usage limit"):
            return final, False
        if waiting and self.open_requests():
            if not self._wait_for_answers():
                return final, False
            text = self.take_answers() + text
        while True:
            self.wait_called = False
            before = self._mark()
            final, status = self._round(text)
            if self.stopping or status == "stopped":
                return "stopped by the user", False
            if isinstance(status, tuple):   # a usage limit: wait it out
                end = status[1] or time.time() + LIMIT_WAITS[min(limits, len(LIMIT_WAITS) - 1)]
                limits += 1
                self._note_running(until=end)
                if not self._pause(end, "usage limit"):
                    return final, False
                self._note_running(until=None)
                text = self.take_answers() + "[glance] The usage limit is over.\n" + self.go_on()
                continue
            if status == "error":
                fails += 1
                if fails <= len(RETRY_WAITS):
                    if not self._pause(time.time() + RETRY_WAITS[fails - 1], "trying again"):
                        return final, False
                    text = self.take_answers() + "[glance] The last step failed, please try again.\n" + self.go_on()
                    continue
                if self.alone() and self.open_tasks():   # nobody to ask: keep trying, slowly
                    self.session.emit("error", detail="It keeps failing: %s" % clip(final, 600))
                    if not self._pause(time.time() + ERROR_WAIT_ALONE, "still failing, trying again"):
                        return final, False
                    text = self.take_answers() + "[glance] The last step failed, please try again.\n" + self.go_on()
                    continue
                choice = self._ask_harness("It keeps failing: %s" % clip(final, 600), [RETRY, STOP])
                if not self.open_tasks():
                    return final, True
                if choice in (None, STOP):
                    return final, False
                fails = 0
                text = self._said(choice) + self.go_on()
                continue
            fails = limits = 0
            self._note_running(resumes=0)
            gate = self._gate_continuation()
            if gate is not None and gate.get("stop"):
                stuck_probs = gate.get("stuck") or []
                detail = "stuck: the same gate problems 3 times in a row\n" + self._gate_format(stuck_probs)
                try:
                    self.session.emit("error", detail=detail[:1200])
                except Exception:
                    pass
                try:
                    proj = self._gate_project(); ag = self._gate_agent_id()
                    q = "Gate problems remain stuck after 3 identical continuations:\n" + self._gate_format(stuck_probs)
                    if isinstance(proj, dict) and ag != "main" and proj.get("id"):
                        from glance import org as _org
                        _org.ask(proj["id"], ag, "question", q)
                    else:
                        self._open(ag, "ask", {"question": q, "options": []}, q, harness=False)
                except Exception:
                    pass
                return detail, False
            if not self.open_tasks():
                if gate is not None:
                    text = self.take_answers() + gate["text"] + "\n" + self.go_on()
                    idle = stale = 0
                    continue
                return final, True
            after = self._mark()
            worked, asked = after[:2] != before[:2], after[2] != before[2]
            stale = 0 if after[0] != before[0] else stale + 1
            idle = 0 if worked or asked else idle + 1
            only_asked = only_asked + 1 if asked and not worked else 0
            stuck = 0 if worked else stuck
            if gate is not None:
                idle = stale = 0
                text = self.take_answers() + gate["text"] + "\n" + self.go_on()
            elif self.has_answers():
                idle = 0
                text = self.take_answers() + self.go_on()
            elif self.open_requests():
                if (worked or asked) and only_asked < IDLE_ROUNDS and not self.wait_called:
                    text = ("[glance] %d request(s) wait for the user. Do everything that is possible without the answers, in every open task. "
                            "If nothing is left, call wait_for_user.\n" % len(self.open_requests())) + self.go_on()
                else:
                    if not self._wait_for_answers():
                        return final, False
                    idle = stale = only_asked = 0
                    text = self.take_answers() + self.go_on()
            elif idle >= 2 and status == "ok" and all(t.get("auto") for _, t in self.open_tasks()):
                # a plain message (often just a question) answered twice without anything left to do
                self._finish_tasks()
                return final, True
            elif (idle >= IDLE_ROUNDS or stale >= STALE_ROUNDS) and self.alone():
                # nobody to ask: a firmer push, resting longer each time it stays stuck (never ends with tasks open)
                self.session.emit("error", detail="No progress for %d rounds: pushing it on" % (idle or stale))
                wait = STUCK_WAITS[min(stuck, len(STUCK_WAITS) - 1)]
                stuck += 1
                if wait and not self._pause(time.time() + wait, "stuck, trying again"):
                    return final, False
                idle = stale = 0
                text = self.take_answers() + STUCK_NUDGE + self.go_on()
            elif idle >= IDLE_ROUNDS or stale >= STALE_ROUNDS:
                choice = self._ask_harness("%s\n\nNo progress for %d rounds. What now?" % (clip(final, 600), idle or stale), [KEEP, FINISHED, STOP])
                if choice == FINISHED:
                    self._finish_tasks()
                if not self.open_tasks():
                    return final, True
                if choice in (None, STOP):
                    return ("stuck: " if choice is None else "stopped: ") + clip(final, 600), False
                idle = stale = 0
                text = self._said(choice) + self.go_on()
            else:
                text = self.go_on()
            if self.stopping:
                return "stopped by the user", False
            n = len(self.open_tasks())
            if not n:   # accepted or removed by the user while it waited
                return final, True
            self.session.emit("continue", icon="start", detail="%d task%s still open, going on" % (n, "" if n == 1 else "s"))

    @staticmethod
    def _said(choice):
        return "" if choice in (KEEP, RETRY) else "The user says: %s\n\n" % choice

    # ---------- waiting ----------
    def _sleep_until(self, ready):
        """Wait until ready() or Stop; True when ready. A long wait frees the engine's process."""
        start, rested = time.time(), False
        while not self.stopping:
            if ready() or not self.open_tasks():   # (the user may finish or remove the tasks meanwhile)
                return True
            if not rested and time.time() - start > REST_AFTER:
                rested = True
                self.rest()
            self.wake.wait(0.5)
            self.wake.clear()
        return False

    def rest(self):
        """Free what the engine holds during a long wait (Claude Code: its process)."""

    def _pause(self, until, why):
        eid = self.session.new_id()
        self.session.emit("wait-model", "start", id=eid, icon="wait-host", data={"until": until},
                          detail="%s, going on at %s" % (why, time.strftime("%H:%M", time.localtime(until + 59))))
        ok = self._sleep_until(lambda: time.time() >= until)
        self.session.emit("wait-model", "end", id=eid, exit=0 if ok else 1)
        return ok

    def _wait_for_answers(self):
        """Until the user answered: all requests, or some and then ANSWER_QUIET seconds nothing more."""
        def ready():
            if not self.open_requests():
                return True
            at = [q["at"] for q in self.requests() if q["state"] == "answered" and not q.get("delivered")]
            return bool(at) and time.time() - max(at) >= ANSWER_QUIET
        self.waiting_user = True
        self._note_running(waiting=True)
        try:
            return self._sleep_until(ready)
        finally:
            self.waiting_user = False
            self._note_running(waiting=False)

    def _ask_harness(self, question, options):
        """glance's own question about this agent; None when it works alone (or Stop)."""
        if self.alone():
            self.session.emit("error", detail=question)
            return None
        fields = {"icon": "wait-user", "detail": question, "data": {"options": options}}
        with self.lock:
            if self.stopping:
                return None
            q = self._open("main", "ask", fields, json.dumps(["harness", question]), harness=True)
        self.waiting_user = True
        try:
            if not self._sleep_until(lambda: q["state"] != "open"):
                return None
        finally:
            self.waiting_user = False
        return None if self.alone() else (q.get("payload") or {}).get("answer")   # (none: the tasks were finished meanwhile)
