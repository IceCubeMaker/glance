"""The agent loop: ask the model, run the tools it calls, repeat until it answers without tools.

Runner = one session's conversation. start() opens a session; say() continues it after a turn ends;
stop() interrupts. A turn repeats rounds until no task is open (rounds.py). Answers to gates/questions arrive
through server.answer_handlers -> Runner.answer().
"""

import json
import os
import pathlib
import re
import threading
import time

from glance import events, org, providers, repair, rounds, schedule, server, tools

SYSTEM = """You are a coding agent.
The user decides which files and folders you may use and can change that at any time. Each message tells you
your working directory and current access; a tool error tells you if something is out of reach. Never try to
get around it; ask for it with request_access if you need more.
The user watches your work as pictures, not text: every tool call is drawn (files you read light up, edits
show as diffs, commands and tests become tiles). So act through tools and keep messages short.

How to work:
- Start by calling `plan` with your steps; call it again whenever a step starts, finishes or is dropped.
- Explore with read/glob/grep before changing code. Change files with write (new files) or edit (existing ones).
- Every task needs a check that can pass or fail (a test, a command, a lint rule). If a task has none, write one first.
  A bug: reproduce it with a failing test, then fix it until the test passes.
- Prove changes work: run the tests or the program with bash. A task with a check is only done when it passes
  (glance runs it when you mark the task done).
- Subtract before you add: remove dead or duplicated code first, then build on the simpler base. Fix root causes;
  never write comments that explain away a workaround (the next agent copies the workaround).
- Put a rule where it is enforced (a type, a test, a lint rule, an API that cannot be misused), not in a prose note.
- Before code that crosses a function or module boundary, settle the caller's side first: how it is called, the
  types, where it lives.
- Principles (the user may steer you by these names): Attack the Premise (two fixes that share an assumption failed
  the same check: test the assumption, not a third fix); Subtract Before You Add; Minimize Reader Load (fewer layers,
  no one-caller wrappers, less hidden state); Outcome-Oriented Execution (go straight to the target design, no
  compatibility leftovers); Exhaust the Design Space (compare 2-3 real options before a big choice).
- Use spawn_subagent with role "review" for a fresh check of non-trivial work.
- Commands that cannot be undone (recursive deletes, git push, sending messages, power off) need the user's
  approval; if denied, don't work around it.
- Ask the user (ask_user) only when you are blocked on a decision that is theirs.
- Approvals, access and questions are queued: you get the answer later, so go on with everything that does not
  depend on it. Look at all your tasks first and ask for what you can foresee in one go, so the user can answer
  it together. Call wait_for_user only when nothing else is left to do.
- Your work ends when every task is marked done with the tasks tool; until then you are sent on.
- When finished, reply with a short summary (no tool call).
"""

SUB_SYSTEM = SYSTEM + """
You are a subagent. Do only this task, then reply with a short report.{review}"""
REVIEW = """
You are reviewing finished work: do not change files. Try to break it: run it, feed it edge cases, run the tests.
Report only findings you proved by running something (the command and what it printed); drop suspicions you could
not show. Start your report with PASS or FAIL followed by that evidence."""

MAX_STEPS = {"main": 80, "sub": 40}   # per round
COOL_OFF = 60   # seconds a model that failed is passed over before it is tried first again
NEEDS_USER = ("ask_user", "request_access", "wait_for_user")   # not offered to an agent that works alone
MAIN_ONLY = ("spawn_subagent", "tasks", "give_task") + NEEDS_USER
ORG_TOOLS = (
    "accept_task",
    "release_task",
    "finish_task",
    "message",
    "create_task",
    "my_seat",
    "approve",
    "reject",
    "request_change",
    "suggest_description",
    "submit_draft",
)

# Base tools visible in the normal agent harness (non-org tool surface).
_BASE_TOOLS = ("read", "glob", "grep", "write", "edit", "bash", "fetch",
               "spawn_subagent", "ask_user", "request_access", "look")


def org_hidden(sid):
    """Tool names hidden from this org agent: group rules plus role permissions."""
    agent = org.load()["agents"].get(sid)
    if not agent:
        return ORG_TOOLS
    seat = org.seat_of(sid)
    if not seat:
        return tuple(t for t in ORG_TOOLS if t != "my_seat")
    role = org.role_of(sid) or {}
    perms = set(role.get("permissions", []))
    group = role.get("group")

    # If no group (legacy), fall back to permission-based behavior.
    if not group:
        hidden = []
        if "run" not in perms:
            hidden.append("bash")
        if "web" not in perms:
            hidden.append("fetch")
        if "spawn" not in perms:
            hidden.append("spawn_subagent")
        if "ask_user" not in perms:
            hidden += ["ask_user", "request_access"]
        if "write" not in perms:
            hidden += ["write", "edit"]
        if "assign" not in perms:
            hidden.append("create_task")
        # hide new org-only tools by default for legacy roles
        hidden += ["approve", "reject", "request_change", "suggest_description", "submit_draft"]
        return tuple(hidden)

    # Group allowlists (spec sections 2/5/6/7). Permission still narrows.
    allow = set()
    if group == "planning":
        allow = {"create_task", "my_seat"}
    elif group == "alignment":
        allow = {"read", "glob", "grep", "bash", "approve", "reject", "my_seat", "message",
                 "request_change", "suggest_description"}
        # read/glob/grep/dead_code - dead_code is not a tool but a bash concept? no, keep normal.
    elif group == "spec":
        allow = {"read", "glob", "grep", "write", "edit", "bash", "fetch",
                 "spawn_subagent", "ask_user", "request_access", "look",
                 "accept_task", "release_task", "finish_task", "message", "my_seat",
                 "request_change", "suggest_description"}
    elif group == "code":
        allow = {"read", "glob", "grep", "write", "edit", "bash", "fetch",
                 "spawn_subagent", "ask_user", "request_access", "look",
                 "accept_task", "release_task", "finish_task", "message", "my_seat",
                 "request_change", "suggest_description"}
    elif group == "docs":
        allow = {"read", "glob", "grep", "write", "edit",
                 "accept_task", "release_task", "finish_task", "message", "my_seat",
                 "request_change", "suggest_description"}
    else:
        allow = set(_BASE_TOOLS) | {"my_seat"}

    # Permission narrows within the group allowlist.
    if "run" not in perms:
        allow.discard("bash")
    if "web" not in perms:
        allow.discard("fetch")
    if "spawn" not in perms:
        allow.discard("spawn_subagent")
    if "ask_user" not in perms:
        allow.discard("ask_user")
        allow.discard("request_access")
    if "write" not in perms:
        allow.discard("write")
        allow.discard("edit")
    if "assign" not in perms:
        allow.discard("create_task")

    all_tools = set(_BASE_TOOLS) | set(ORG_TOOLS)
    return tuple(sorted(all_tools - allow))


def org_stint(sid):
    return org.load()["agents"].get(sid, {}).get("stint", 0)


# playbooks (after pstack's): the steps a kind of task goes through, given to the agent when it takes the task on
PLAYBOOKS = {
    "bug fix": ["Reproduce it: a failing test or command that shows the bug", "Find the root cause, not the symptom",
                "Fix it until the failing test passes", "Run the whole test suite", "Mark the task done (its checks run)"],
    "investigation": ["Write down 2-3 hypotheses", "Test each with a command; keep only what a run proves",
                      "Answer with the evidence (commands and what they printed)"],
    "refactor": ["Pin today's behaviour with tests", "Subtract: remove dead code first",
                 "Change in small steps, tests passing after each", "Converge on the target design, no compatibility leftovers"],
    "feature": ["Settle the boundary: how callers use it, the types, where it lives", "Subtract what is in the way",
                "Build it in small steps, each checked", "Add a check (a test) that proves it works",
                "Have a reviewer try to break it", "Mark the task done (its checks run)"],
}


def min_note(t):
    """A task that must be worked on for a while: how far it is (for the agent's task list)."""
    if not t.get("min_minutes") or t.get("state") not in ("todo", "doing", "redo"):
        return ""
    done = int((t.get("worked") or 0) / 60)
    return "  -- must be worked on for %d min before it can be done (%d min so far)" % (t["min_minutes"], done)


MORE_WORK = ("Look for more to do within this task: edge cases, tests for untested paths, error handling and messages, "
             "docs, removing dead code, simplifying, performance, and a reviewer subagent trying to break it.")


def playbook(text):
    """(kind, steps) for a task's text."""
    t = text.lower()
    if re.search(r"\b(bug|fix|broken|crash|error|fails?|failing|wrong|regression)\b", t):
        return "bug fix", PLAYBOOKS["bug fix"]
    if re.search(r"\b(investigat\w*|why|find out|research|look into|figure out|understand)\b", t):
        return "investigation", PLAYBOOKS["investigation"]
    if re.search(r"\b(refactor\w*|clean ?up|restructur\w*|simplif\w*|rewrite|migrat\w*)\b", t):
        return "refactor", PLAYBOOKS["refactor"]
    return "feature", PLAYBOOKS["feature"]


def workdir_of(meta):
    """Where the agent's commands start: the session folder if it is still granted, else the first
    read+write grant, else the first grant (a file grant: its folder), else /tmp."""
    grants = tools.normalize_grants(meta["grants"]) if "grants" in meta else []
    if "grants" not in meta and meta.get("root"):
        return meta["root"]
    root = meta.get("root")
    if root and tools.grant_for(pathlib.Path(root), grants):
        return root
    for mode in ("rw", "ro"):
        for g in grants:
            if g["mode"] == mode:
                return g["path"] if os.path.isdir(g["path"]) else os.path.dirname(g["path"])
    return "/tmp"


class Stopped(Exception):
    pass


class Agent:
    def __init__(self, runner, agent_id, system, kind="main"):
        self.runner, self.id, self.kind = runner, agent_id, kind
        self.messages = [{"role": "system", "content": system}]
        self.org_stint = (
            None  # the org stint this agent started with (main agents only)
        )
        self.call = None  # optional provider.chat used instead of r.call_model (subagents with a template)

    def _org_wipe(self, user_text):
        """Forget earlier messages when the org stint changed (the agent moved to another seat)."""
        sid = self.runner.session.id
        stint = org_stint(sid)
        if self.org_stint is None:
            self.org_stint = stint
            return
        if stint == self.org_stint:
            return
        self.messages = [
            self.messages[0],
            {
                "role": "user",
                "content": "[glance] You moved to another seat; what you were doing before is forgotten.\n"
                + user_text,
            },
        ]
        self.org_stint = stint

    def _org_inbox(self):
        """Append unread desk messages to the newest user message, once each (inbox marks them read)."""
        sid = self.runner.session.id
        if sid not in org.load()["agents"]:
            return
        msgs = org.inbox(sid)
        if not msgs:
            return
        body = "\n".join(
            "%s: %s%s"
            % (
                title_of(m["from"]),
                m["text"],
                " (to you)" if m.get("to") == sid else "",
            )
            for m in msgs
        )
        self.messages[-1]["content"] = (
            str(self.messages[-1].get("content") or "")
            + "\n\n[glance] Messages at your desk:\n"
            + body
        )

    def compact_if_needed(self):
        r = self.runner
        limit = r.context_limit()
        before = tokens(self.messages)
        if before < limit * COMPACT_AT or len(self.messages) < 6:
            return False
        # keep the newest messages up to KEEP_TAIL of the context, starting at an assistant/user message
        cut, kept = len(self.messages), 0
        for i in range(len(self.messages) - 1, 1, -1):
            kept += tokens([self.messages[i]])
            if kept > limit * KEEP_TAIL:
                break
            if self.messages[i]["role"] in ("assistant", "user"):
                cut = i
        if cut >= len(self.messages) - 1 or cut <= 2:
            cut = max(2, next((i for i in range(len(self.messages) - 2, 1, -1) if self.messages[i]["role"] in ("assistant", "user")), 2))
        middle = self.messages[1:cut]
        cid = r.session.new_id()
        r.session.emit("compact", "start", agent=self.id, id=cid, detail="summarising %d older messages" % len(middle))
        try:
            reply = r.chat_on_host([{"role": "user", "content": SUMMARY + _transcript(middle)}], [])
            summary = (reply.text or "").strip() or "(no summary)"
        except Stopped:
            raise
        except Exception as e:
            summary = "(the summary failed: %s; earlier messages were dropped)" % e
        note = {"role": "user", "content": "[glance] Your conversation was compacted. Summary of your earlier work:\n" + summary}
        tail = self.messages[cut:]
        if tail and tail[0]["role"] == "user":   # no two user messages in a row
            tail[0] = dict(tail[0], content=note["content"] + "\n\n" + str(tail[0]["content"]))
            self.messages = [self.messages[0]] + tail
        else:
            self.messages = [self.messages[0], note] + tail
        after = tokens(self.messages)
        r.session.emit("compact", "end", agent=self.id, id=cid, exit=0,
                       data={"before": before, "after": after, "summary": summary[:4000], "dropped": len(middle)})
        return True

    def turn(self, user_text):
        """One round: until the model answers without tools. Returns (final text, status), see rounds.Rounds."""
        r = self.runner
        if self.messages[-1]["role"] == "user":   # the last round failed before the model answered
            user_text = "%s\n\n%s" % (self.messages.pop()["content"], user_text)
        self.messages.append({"role": "user", "content": user_text})
        if self.kind == "main":
            self._org_wipe(user_text)
        r.root = r.workdir()
        ctx = tools.Ctx(r.session, self.id, r.root, spawn=r.spawn if self.kind == "main" else None, claims=Claims(r, self.id),
                        brief=r if self.kind == "main" else None,
                        waiter=lambda kind, fields: r.gate(self.id, kind, fields), stopped=lambda: r.stopping,
                        grants=lambda: r.session.meta["grants"] if "grants" in r.session.meta
                        else [{"path": str(r.root), "mode": "rw"}])   # sessions from before grants existed
        # tell the model what it may use (access may have changed since its last turn)
        self.messages[-1]["content"] += "\n\n[glance] Working directory: %s. Your access right now: %s" % (r.root, ctx.access_text())
        if self.kind == "main":
            self.messages[-1]["content"] += r.brief_text()
            self.brief_seen = r.brief_version
        retries = 0
        loops = repair.Loops()
        for _ in range(MAX_STEPS[self.kind]):
            hidden = MAIN_ONLY if self.kind != "main" else NEEDS_USER if r.alone() else ()
            if not r.session.meta.get("can_task"):   # the user allowed it to give tasks to nobody
                hidden = tuple(hidden) + ("give_task",)
            sid = self.runner.session.id if self.kind == "main" else self.id
            hidden = tuple(hidden) + org_hidden(sid)
            if self.kind == "main" and r.session.meta.get("draft_project"):
                allow = {"read", "glob", "grep", "submit_draft"}
                hidden = tuple(s["name"] for s in tools.SPECS if s["name"] not in allow)
            specs = [s for s in tools.SPECS if s["name"] not in hidden]
            if r.stopping:
                return "stopped by the user", "stopped"
            try:
                self.compact_if_needed()
            except Stopped:
                return "stopped by the user", "stopped"
            # identity or tasks edited while it works: told before its next step (added to the newest message,
            # which has not been sent yet, so the conversation stays well-formed)
            if self.kind == "main" and getattr(self, "brief_seen", None) != r.brief_version:
                self.messages[-1]["content"] = str(self.messages[-1].get("content") or "") + \
                    "\n\n[glance] The user changed your identity or tasks." + r.brief_text()
                self.brief_seen = r.brief_version
            if self.kind == "main" and r.has_answers():   # answered while it worked: told before its next step
                self.messages[-1]["content"] = str(self.messages[-1].get("content") or "") + "\n\n" + r.take_answers()
            if self.kind == "main":
                self._org_wipe(self.messages[-1]["content"])
                self._org_inbox()
            wid = r.session.new_id()
            r.session.emit("wait-model", "start", agent=self.id, id=wid)
            try:
                caller = self.call if self.call is not None else r.call_model
                reply = caller(self.messages, specs)
            except Stopped:
                r.session.emit("wait-model", "end", agent=self.id, id=wid, exit=1)
                return "stopped by the user", "stopped"
            except providers.ProviderError as e:
                r.session.emit("wait-model", "end", agent=self.id, id=wid, exit=1)
                # a daily quota or a long server-requested wait will not clear by retrying now
                daily = "per-day" in str(e) or "per day" in str(e) or (e.retry_after or 0) > 90
                if e.retry and not daily and retries < 4 and not r.falls_on:
                    retries += 1
                    wait = min(e.retry_after or 5 * 2**retries, 90)
                    r.session.emit(
                        "error",
                        agent=self.id,
                        detail="%s (retrying in %d s)" % (e, wait),
                    )
                    end = time.time() + wait
                    while time.time() < end and not r.stopping:
                        time.sleep(0.5)
                    continue
                r.session.emit("error", agent=self.id, detail=str(e))
                return str(e), (
                    "wait",
                    time.time() + (e.retry_after or 3600),
                ) if daily else "error"
            retries = 0
            # small models: tool calls written as text are rescued; names, argument names, JSON and types repaired
            # (each repair is told to the model with the result and counted here, never passed off as a clean call)
            names = {s["name"] for s in specs}
            rescued = 0
            if not reply.tool_calls and reply.text:
                found = repair.rescue_calls(reply.text, names)
                if found:
                    reply.tool_calls = [dict(c, id="call_" + os.urandom(4).hex()) for c in found]
                    reply.raw, rescued = None, len(found)   # (the native reply has no such calls: rebuilt from these)
            notes = {}
            fixed = []
            for call in reply.tool_calls or []:
                call, said = repair.normalise(call, specs)
                fixed.append(call)
                if said:
                    notes[call["id"]] = said
            reply.tool_calls = fixed
            info = dict({"usage": reply.usage} if reply.usage else {}, **({"rescued": rescued} if rescued else {}),
                        **({"repaired": len(notes)} if notes else {}))
            r.session.emit("wait-model", "end", agent=self.id, id=wid, exit=0, data=info or None)
            msg = {"role": "assistant", "content": reply.text, "tool_calls": reply.tool_calls}
            if reply.raw is not None:
                msg["raw"] = reply.raw
            if getattr(reply, "raw_text", None):
                msg["raw_text"] = reply.raw_text
            self.messages.append(msg)
            if reply.text and not rescued:   # (a rescued call is shown as the action it is, not as a message)
                r.session.emit("say", agent=self.id, detail=reply.text)
            if not reply.tool_calls:
                return reply.text or "", "ok"
            for call in reply.tool_calls:
                # every tool call gets a result (providers reject a history with an unanswered call)
                if r.stopping:
                    text, err = "not run: stopped by the user", True
                else:
                    try:
                        text, err = tools.run(ctx, call["name"], call["args"])
                    except Exception as e:
                        text, err = "harness error: %s: %s" % (type(e).__name__, e), True
                    text = repair.fit(text, r.context_limit())
                    if loops.see(call["name"], call["args"], text):   # (the bare result: notes differ between calls)
                        if loops.count == repair.Loops.AT:
                            r.session.emit("loop", agent=self.id, detail="the same %s call %d times in a row" % (call["name"], loops.count))
                        text += repair.Loops.note(loops.count)
                    if notes.get(call["id"]):
                        text = "[glance] %s.\n%s" % ("; ".join(notes[call["id"]]), text)
                res = {"role": "tool", "tool_call_id": call["id"], "name": call["name"], "content": text}
                if err:
                    res["is_error"] = True
                self.messages.append(res)
        if self.kind != "main":
            r.session.emit("error", agent=self.id, detail="stopped after %d steps" % MAX_STEPS[self.kind])
        return "step limit reached", "limit"


# ---------- compaction ----------
# Before each model call: if the conversation is past COMPACT_AT of the model's context, older messages are
# replaced by a summary the model writes itself; the last part stays word for word. The cut never separates a
# tool call from its results (the kept part starts at an assistant or user message).
COMPACT_AT, KEEP_TAIL = 0.7, 0.3
SUMMARY = """Below is the earlier part of your own work as a coding agent. Write a summary you can continue from:
the task, decisions made, files read and changed (full paths), what works and what failed, the current state,
and the next steps. Be concise (at most 300 words). Plain text, no tool calls.

"""


def tokens(messages):
    """Rough token count: 4 characters per token over everything sent."""
    n = 0
    for m in messages:
        n += len(str(m.get("content") or "")) + len(json.dumps(m.get("tool_calls") or []))
    return n // 4 + 1


def _transcript(msgs, limit=60000):
    lines = []
    for m in msgs:
        if m["role"] == "assistant":
            calls = "; ".join("%s(%s)" % (c["name"], json.dumps(c["args"])[:300]) for c in m.get("tool_calls") or [])
            lines.append("assistant: %s%s" % ((m.get("content") or "")[:1500], (" [tools: %s]" % calls) if calls else ""))
        elif m["role"] == "tool":
            lines.append("result of %s: %s" % (m.get("name"), str(m.get("content"))[:800]))
        else:
            lines.append("%s: %s" % (m["role"], str(m.get("content"))[:2000]))
    text = "\n".join(lines)
    return text[-limit:]


class Runner(rounds.Rounds):
    falls_on = False   # a later model can take over the round: give up on a failed call at once (claudecode.py)
    group = None       # the models this round's calls go to, when not the whole chain (claudecode.py)

    def __init__(self, session, provider, root=None, chain=None):
        # chain: the agent's models in priority order; provider = the one answering now (the first at the start)
        self.session, self.provider = session, provider
        self.chain = chain or [provider]
        self.cool = {}   # label -> unix time a failed model is tried first again
        self.busy = False
        self.stopping = False
        self.lock = threading.Lock()
        self.init_rounds()
        self.root = root or self.workdir()
        self.main = Agent(self, "main", SYSTEM)

    def workdir(self):
        return workdir_of(self.session.meta)

    # --- turns ---
    def say(self, text, free=False):
        """The user's message starts a turn; without an open task it becomes one, so the agent stays on it until
        it is finished. free=True: just run it, no task (the agent does what it was told and stops when it answers;
        open tasks, if there are any, still keep it going). Returns True, or the reason it cannot start (still busy)."""
        if self.busy:
            return "the agent is still working"
        if free and not self.open_tasks():
            text += "\n\n[glance] This is a one-off request, not a task: do it, then answer with a short summary."
        if not free and not self.open_tasks():
            self.session.meta["tasks"] = (self.session.meta.get("tasks") or []) + [{"text": text.strip()[:2000], "state": "todo", "auto": True}]
            self.brief_version += 1
            self._tasks_changed("user")
        return self.begin(text)

    def _round(self, text):
        return self.main.turn(text)

    def call_model(self, messages, specs):
        """provider.chat in a worker thread, so Stop does not wait for a slow model. A stopped call is
        abandoned (its reply is dropped when it arrives)."""
        box = {}

        def work():
            try:
                box["reply"] = self.chat_on_host(list(messages), specs)
            except Exception as e:
                box["error"] = e
        t = threading.Thread(target=work, daemon=True)
        t.start()
        while t.is_alive():
            t.join(0.2)
            if self.stopping:
                raise Stopped()
        if "error" in box:
            raise box["error"]
        return box["reply"]

    def context_limit(self):
        """Tokens the conversation must fit: the smallest of the models that may answer it next."""
        return min(getattr(p, "context", 64000) for p in self.group or self.chain)

    def chat_on_host(self, messages, specs):
        """The agent's models in priority order: a call that fails for any reason goes to the next one. A model
        that failed waits COOL_OFF seconds (or as long as its server asked) before it is tried first again;
        all failed = the last error."""
        cands = self.group or self.chain
        now = time.time()
        order = [p for p in cands if self.cool.get(providers.label(p), 0) <= now] or cands
        last = None
        for i, p in enumerate(order):
            if self.stopping:
                raise Stopped()
            try:
                reply = self._chat_one(p, messages, specs)
            except Stopped:
                raise
            except Exception as e:
                last = e if isinstance(e, providers.ProviderError) else providers.ProviderError(
                    "%s: %s: %s" % (providers.label(p), type(e).__name__, e), retry=True)
                if len(cands) > 1:
                    self.cool[providers.label(p)] = time.time() + min(last.retry_after or COOL_OFF, 3600)
                if i + 1 < len(order):
                    self.session.emit("error", detail="%s failed (%s), using %s instead"
                                      % (providers.label(p), last, providers.label(order[i + 1])))
                continue
            self.cool.pop(providers.label(p), None)
            self.provider = p
            return reply
        raise last

    def _chat_one(self, provider, messages, specs):
        """provider.chat, holding one of its machine's slots for just this call (see providers.HostGate)."""
        gate = getattr(provider, "gate", None)
        if gate is None:
            return provider.chat(messages, specs)
        qid = []

        def waiting(ahead):
            qid.append(self.session.new_id())
            self.session.emit("wait-model", "start", id=qid[0], icon="wait-host",
                              detail="waiting for %s (%d ahead)" % (provider.host, ahead), data={"host": provider.host, "ahead": ahead})
        ok = gate.acquire(stopped=lambda: self.stopping, on_wait=waiting)
        if qid:
            self.session.emit("wait-model", "end", id=qid[0], exit=0 if ok else 1)
        if not ok:
            raise Stopped()
        try:
            return provider.chat(messages, specs)
        finally:
            gate.release()

    # ---------- identity and tasks (the user edits both at any time) ----------
    brief_version = 0

    def brief_text(self):
        meta = self.session.meta
        is_org = bool(org.load()["agents"].get(self.session.id))
        out = ""
        identity = (meta.get("identity") or "").strip()
        if identity and not is_org:
            out += "\n\n[glance] Your identity and overall goals:\n" + identity
        tasks = meta.get("tasks") or []
        if tasks:
            out += ("\n\n[glance] Your tasks. When you take one on: mark it doing, then call plan with its subtasks and keep "
                    "them updated. Mark it done when it is finished (the user then accepts it or sends it back with feedback):\n"
                    + "\n".join(
                        "%d. [%s] %s%s%s%s%s" % (i + 1, t.get("state", "todo"), t.get("text", ""),
                                             min_note(t),
                                             ("  -- check (must pass to be done): " + t["check"]) if t.get("check") else "",
                                             ("  -- feedback: " + t["feedback"]) if t.get("state") == "redo" and t.get("feedback") else "",
                                             "".join("\n     - [%s] %s" % (st.get("state"), st.get("text")) for st in t.get("subtasks") or []))
                        for i, t in enumerate(tasks)))
        if self.alone():
            out += "\n\n[glance] " + rounds.ALONE
        if meta.get("gates"):
            out += ("\n\n[glance] Checks every task must pass before it counts as done (glance runs them when you mark a "
                    "task done; run them yourself before): %s" % "; ".join(meta["gates"]))
        if meta.get("repos"):
            say = {"push": "push", "force": "force push", "prs": "pull requests", "issues": "issues"}
            out += ("\n\n[glance] GitHub repos the user gave you (these run without approval, with the user's credentials; "
                    "run them on their own or with plain git add/commit, not mixed with other commands): %s."
                    % "; ".join("%s (%s)" % (k, ", ".join(say[p] for p in tools.REPO_PERMS if v.get(p))) for k, v in meta["repos"].items()))
        names = [n for n in (title_of(x) for x in meta.get("can_task") or []) if n]
        if names:
            out += ("\n\n[glance] You may give tasks to these agents with give_task (by name): %s. Give a task when a "
                    "part of the work is theirs; they work on it on their own." % ", ".join(names))
        if meta.get("deadline"):
            left = max(0, int((meta["deadline"] - time.time()) / 60))
            out += ("\n\n[glance] You have until %s (about %d minutes) for this work, then you are stopped. Work so that "
                    "everything is in a working state at any time, and mark tasks done as soon as they are."
                    % (time.strftime("%H:%M", time.localtime(meta["deadline"])), left))
        if is_org:
            out += org_brief(self.session.id)
        return out

    def set_brief(self, identity=None, tasks=None, title=None, no_questions=None):
        meta = self.session.meta
        if no_questions is not None:
            meta["no_questions"] = bool(no_questions)
        if identity is not None:
            meta["identity"] = str(identity)[:20000]
        if tasks is not None:
            clean = []
            worked_before = {t.get("text"): t.get("worked") or 0 for t in meta.get("tasks") or []}
            for t in tasks[:200]:
                if isinstance(t, dict) and str(t.get("text", "")).strip():
                    item = {"text": str(t["text"]).strip()[:2000],
                            "state": t.get("state") if t.get("state") in ("todo", "doing", "review", "accepted", "redo") else "todo"}
                    if t.get("feedback"):
                        item["feedback"] = str(t["feedback"])[:2000]
                    if t.get("auto"):
                        item["auto"] = True
                    if isinstance(t.get("schedule"), str):
                        item["schedule"] = t["schedule"][:40]
                    if isinstance(t.get("trigger"), str):
                        item["trigger"] = t["trigger"][:40]
                    if isinstance(t.get("from"), str):   # given by another agent
                        item["from"] = t["from"][:40]
                    mins = t.get("min_minutes")
                    if isinstance(mins, (int, float)) and not isinstance(mins, bool) and 0 < mins <= 24 * 60:   # must be worked on this long
                        item["min_minutes"] = int(mins)
                        sent = float(t.get("worked") or 0) if isinstance(t.get("worked"), (int, float)) else 0.0
                        item["worked"] = max(sent, worked_before.get(item["text"], 0))   # (the page's copy may be older)
                    if isinstance(t.get("check"), str) and t["check"].strip():   # a command that must pass for it to count as done
                        item["check"] = t["check"].strip()[:500]
                        c = t.get("checked")
                        if isinstance(c, dict) and c.get("check") == item["check"]:   # its last result, while the check is the same
                            item["checked"] = {"ok": bool(c.get("ok")), "ts": c.get("ts"), "check": item["check"]}
                    clean.append(item)
            meta["tasks"] = clean
        if title is not None and str(title).strip():
            meta["title"] = str(title).strip()[:70]
        self.brief_version += 1
        self._tasks_changed("user")
        if no_questions:   # nobody answers from now on
            self.close_requests(auto=True)

    def give_task(self, name, text):
        """The give_task tool: another agent this one may give tasks to gets `text` as a task, and gets to work on it
        now when it is free (else as soon as it is). Returns the text for the model; ToolError when not allowed."""
        allowed = [x for x in self.session.meta.get("can_task") or [] if x != self.session.id]
        hit = [sid for sid in allowed if sid == name or (title_of(sid) or "").lower() == name.lower()]
        if not hit:
            raise tools.ToolError("you may not give tasks to %r. You may give tasks to: %s"
                                  % (name, ", ".join(filter(None, map(title_of, allowed))) or "nobody"))
        r = runner_for(hit[0])
        if r is None:
            raise tools.ToolError("%s was deleted or cannot run" % name)
        me = self.session.meta.get("title") or self.session.id
        with r.lock:
            tasks = r.session.meta.setdefault("tasks", [])
            tasks.append({"text": text[:2000], "state": "todo", "from": self.session.id})
            number = len(tasks)
        r.brief_version += 1
        r._tasks_changed("agent")
        self.session.emit("give", icon="delegate", target=r.session.meta.get("title") or r.session.id, detail=text[:500],
                          data={"to": r.session.id, "number": number})
        started = not r.busy and r.begin("[glance] %s gave you a task (task %d).\n%s" % (me, number, r.go_on())) is True
        return "task %d given to %s; it %s." % (number, r.session.meta.get("title") or r.session.id,
                                                 "starts on it now" if started else "is busy and gets to it after its current work")

    def set_task(self, number, state):
        tasks = self.session.meta.get("tasks") or []
        if not 1 <= number <= len(tasks):
            raise tools.ToolError("there is no task %d (you have %d)" % (number, len(tasks)))
        t = tasks[number - 1]
        if t.get("state") == "accepted":
            raise tools.ToolError("task %d was already accepted by the user" % number)
        # crossing off means "please review": only the user accepts
        t["state"] = "review" if state == "done" else state
        self.session.save_meta()
        self.session.emit("tasks", data={"identity": self.session.meta.get("identity", ""), "tasks": tasks, "by": "agent"})
        if state == "doing" and not t.get("subtasks"):
            kind, steps = playbook(t.get("text", ""))
            return ("task %d is now doing. Playbook (%s):\n%s\nCall plan with these as its subtasks (adapt them to the task)."
                    % (number, kind, "\n".join("%d. %s" % (k + 1, s) for k, s in enumerate(steps))))
        return "task %d is now %s" % (number, "waiting for the user's review" if state == "done" else state)

    def attach_plan(self, steps):
        """The plan of the task being done = its subtasks (shown under it in the page)."""
        tasks = self.session.meta.get("tasks") or []
        k = next((i for i, t in enumerate(tasks) if t.get("state") == "doing"), None)
        if k is None:   # a plan while tasks are open: it belongs to the first open one, which is now being done
            k = next((i for i, t in enumerate(tasks) if t.get("state") in ("todo", "redo")), None)
            if k is None:
                return ""
            tasks[k]["state"] = "doing"
        tasks[k]["subtasks"] = [{"text": s["text"], "state": s["state"]} for s in steps]
        self.session.save_meta()
        self.session.emit("tasks", data={"identity": self.session.meta.get("identity", ""), "tasks": tasks, "by": "agent"})
        return " as the subtasks of task %d" % (k + 1)

    def review(self, number, accept, feedback="", check=None):
        """The user's verdict on a crossed-off task: accepted, or back to the agent with feedback (and, optionally, the
        check that proves the fix: from then on the task is only done when it passes)."""
        tasks = self.session.meta.get("tasks") or []
        if not 1 <= number <= len(tasks):
            raise ValueError("there is no task %d" % number)
        t = tasks[number - 1]
        if accept:
            t["state"] = "accepted"
            t.pop("feedback", None)
        else:
            t["state"] = "redo"
            t["feedback"] = (feedback or "").strip()[:2000] or "please redo it"
            if isinstance(check, str) and check.strip():   # the user's own proof of the fix: it decides from now on
                t["check"] = check.strip()[:500]
                t.pop("checked", None)
        self.brief_version += 1
        self.session.save_meta()
        self.session.emit("tasks", data={"identity": self.session.meta.get("identity", ""), "tasks": tasks, "by": "user",
                                         "review": {"number": number, "accepted": bool(accept), "feedback": t.get("feedback")}})
        if not accept and not self.busy:   # send it back to work at once
            proof = ("\nThe user's check for it (it must pass before the task counts as done): %s" % t["check"]) if t.get("check") else ""
            self.say("Redo task %d (%s). Feedback from the user: %s%s\n\n[glance] Make this correction stick: first turn it "
                     "into a check that fails now (a test, a lint rule, a type, an assertion), then fix the cause until it "
                     "passes, so the same mistake cannot come back. A note in a prompt or a comment is not enough."
                     % (number, t["text"], t["feedback"], proof))
        return t

    def last_say(self):
        for e in reversed(self.session.events):
            if e.get("kind") == "say" and e.get("detail"):
                return e["detail"][:300]
        return ""

    def decide(self, asker, path, reason):
        """This agent's answer to a claim request: (share|release|deny, reason), from its own model."""
        recent = [("%s %s" % (e["kind"], e.get("target") or ""))[:120] for e in self.session.events
                  if e.get("phase") == "start" and e.get("kind") != "wait-model"][-12:]
        task = self.session.meta.get("prompt") or next((e["data"].get("prompt") for e in reversed(self.session.events)
                                                         if e.get("kind") == "start" and (e.get("data") or {}).get("prompt")), "") or "?"
        prompt = DECIDE.format(me=self.session.meta.get("title") or self.session.id, task=task[:500],
                               recent="\n".join(recent) or "(none)", asker=asker, path=path, reason=reason[:500])
        box = {}

        def work():
            try:
                box["reply"] = self.chat_on_host([{"role": "user", "content": prompt}], [])
            except Exception as e:
                box["error"] = e
        t = threading.Thread(target=work, daemon=True)
        t.start()
        t.join(ASK_TIMEOUT)
        if "reply" not in box:
            return "deny", "did not answer" if t.is_alive() else "could not answer (%s)" % box.get("error")
        obj = providers.first_json_object(box["reply"].text or "") or {}
        d = obj.get("decision")
        if d not in ("share", "release", "deny"):
            return "deny", "no clear answer"
        return d, str(obj.get("reason") or "")[:300]

    def spawn(self, task, role, agent_id, template=None, call=None, system=None):
        sys = system or SUB_SYSTEM.format(review=REVIEW if role == "review" else "")
        sub = Agent(self, agent_id, sys, "sub")
        if call is not None:
            sub.call = call
        report, status = sub.turn(task)
        return report, status == "ok"

    def stop(self):
        with self.lock:
            self.stopping = True
        self.close_requests()
        self.wake.set()
        if org.load()["agents"].get(self.session.id):
            org.set_duty(self.session.id, False)

    def settle_access(self, q, clean):
        """The access the user chose for request `q`, added to what the agent has, together with closing the request:
        a Stop (or the switch to working alone) while the folder is checked leaves no access behind. False = closed."""
        path = q["data"]["path"]
        with grants_lock:
            meta = self.session.meta
            have = meta["grants"] if "grants" in meta else [{"path": str(self.root), "mode": "rw"}]
            new = _checked_grants([g for g in have if g["path"] != path] + [{"path": path, "mode": clean["mode"]}])
            with self.lock:
                if q["state"] != "open":
                    return False
                meta["grants"] = new
                self._settle(q, clean)
                self.session.emit("access", data={"grants": new})
        return True


runners = {}


COLOURS = 8   # the page has a palette of 8 agent colours
# one lock around "check exclusivity, then save": two requests at once must not both win the same folder
grants_lock = threading.RLock()   # re-entered: start() -> say()


# ---------- agents and claims ----------
# An agent is every session you have not deleted (✕), running or not. Agents from before a server restart get
# a runner again when needed (a message, access change, or a claim question wakes them; their conversation
# history is not kept across restarts, only their events).
#
# An agent claims a file when it reads it (if no other agent holds it) or writes it. To edit a file other
# agents have claimed, it asks each of them; each decides with its own model:
#   share   - both claim it now (a third agent then has to ask both)
#   release - it no longer needs the file: it un-claims it and the asker takes it over
#   deny    - the edit does not happen
ASK_TIMEOUT = 120


def agent_sessions():
    """Every agent that counts: sessions not deleted."""
    out = []
    for meta in events.list_sessions():
        if meta.get("closed"):
            continue
        s = events.get(meta.get("id"))
        if s is not None:
            out.append(s)
    return out


def runner_for(sid):
    """The runner of an agent, created again for agents from before a restart. None if deleted/unknown."""
    with grants_lock:
        r = runners.get(sid)
        if r is not None:
            return r
        s = events.get(sid)
        if s is None or s.meta.get("closed") or not s.meta.get("provider"):
            return None
        try:
            chain = providers.chain(providers.entries_of(s.meta))
        except providers.ProviderError:
            return None
        r = runner_class(chain)(s, chain[0], s.meta.get("root"), chain=chain)
        runners[sid] = r
        return r


def runner_class(chain):
    """Agents with Claude Code among their models run on claudecode.py's runner (it hands rounds to glance's own
    loop for the other models); all others run glance's."""
    if any(getattr(p, "engine", None) == "claude-code" for p in chain):
        from glance import claudecode
        return claudecode.ClaudeCodeRunner
    return Runner


def holders(path, but=None):
    """Sessions (other than `but`) that claim `path`."""
    return [s for s in agent_sessions() if s is not but and path in s.meta.get("claims", [])]


DECIDE = """You are the agent "{me}". Another agent wants to edit a file you claimed (you read or edited it).
Your task: {task}
Your recent actions:
{recent}

Agent "{asker}" wants to edit {path}. Its reason: {reason}

Do you still need this file? Answer with ONE JSON object only:
  {{"decision": "share", "reason": "..."}}    you still use it, but it may edit too (you both claim it)
  {{"decision": "release", "reason": "..."}}  you are done with it: you give it up and it takes it over
  {{"decision": "deny", "reason": "..."}}     it must not edit it now"""


class Claims:
    """The claims hooks one agent's tools use (see tools.Ctx)."""

    def __init__(self, runner, agent_id):
        self.r, self.agent = runner, agent_id

    def _mine(self):
        return self.r.session.meta.setdefault("claims", [])

    def claim(self, path):
        with grants_lock:
            mine = self._mine()
            if path not in mine:
                mine.append(path)
                self.r.session.save_meta()

    def claim_if_free(self, path):
        """Reading claims a file only if nobody holds it: reading first must not be a way around asking."""
        with grants_lock:
            if not holders(path, but=self.r.session):
                self.claim(path)

    def locked(self):
        mine = set(self._mine())
        return sorted({p for s in agent_sessions() if s is not self.r.session
                       for p in s.meta.get("claims", []) if p not in mine})

    def permit(self, path, reason):
        if path in self._mine():
            return True, ""
        others = holders(path, but=self.r.session)
        if not others:
            return True, ""
        me = self.r.session
        reason = (reason or "").strip() or self.r.last_say() or "to make its changes"
        cid = me.new_id()
        me.emit("claim", "start", agent=self.agent, id=cid, target=path,
                detail="asks %s to edit it" % ", ".join('"%s"' % o.meta.get("title") for o in others),
                data={"file": path, "reason": reason, "to": [{"id": o.id, "title": o.meta.get("title")} for o in others]})
        decisions = []
        for o in others:   # one at a time, each answer shown as it comes; asking an idle agent wakes it
            orun = runner_for(o.id)
            d, why = orun.decide(me.meta.get("title") or me.id, path, reason) if orun else ("deny", "cannot be reached")
            decisions.append({"id": o.id, "title": o.meta.get("title"), "decision": d, "reason": why})
            o.emit("claim", target=path, detail='"%s" asked to edit it: %s (%s)' % (me.meta.get("title"), d, why),
                   data={"file": path, "from": me.id, "from_title": me.meta.get("title"), "decision": d, "reason": why})
            if d == "deny":
                break
        granted = len(decisions) == len(others) and all(x["decision"] in ("share", "release") for x in decisions)
        if granted:
            with grants_lock:
                for x, o in zip(decisions, others):
                    if x["decision"] == "release" and path in o.meta.get("claims", []):
                        o.meta["claims"].remove(path)
                        o.save_meta()
                self.claim(path)
        me.emit("claim", "end", agent=self.agent, id=cid, exit=0 if granted else 1, data={"decisions": decisions, "granted": granted})
        if granted:
            return True, ""
        no = [x for x in decisions if x["decision"] == "deny"]
        return False, '%s is claimed by "%s", which denied the edit: %s. Work on something else or ask the user.' % (
            path, no[0]["title"] if no else "?", no[0]["reason"] if no else "no answer")


def start(root, provider_name, model, prompt, title=None, identity=None, models=None):
    """A new agent. With a root and a prompt it starts working on that folder at once (scripts, tests).
    Without them it waits, with no access: the user grants files/folders on the map, then sends its task.
    models: its models in priority order, [{"provider", "model"}] (default: just provider_name/model); when one
    fails the next one answers."""
    entries = providers.clean_entries(models or [{"provider": provider_name, "model": model}])
    s = _start(root, entries, prompt, title)
    if identity:
        s.meta["identity"] = str(identity)[:20000]
        s.save_meta()
    return s


def _start(root, entries, prompt, title):
    chain = providers.chain(entries)
    if root:
        try:
            root = str(tools.check_root(root))
        except tools.ToolError as e:
            raise ValueError(str(e))
    title = (title or "").strip()[:70] or (" ".join(prompt.split())[:70] if prompt else "Agent %d" % (len(events.list_sessions()) + 1))
    used = {r.session.meta.get("colour") for r in runners.values()}
    colour = next((c for c in range(COLOURS) if c not in used), len(events.list_sessions()) % COLOURS)
    s = events.create({"title": title, "root": root, "provider": entries[0]["provider"], "model": entries[0]["model"],
                       "models": entries, "prompt": prompt,
                       "grants": [{"path": root, "mode": "rw"}] if root else [], "colour": colour})
    s.emit("start", data=s.meta)
    r = runner_class(chain)(s, chain[0], root, chain=chain)
    runners[s.id] = r
    if prompt:
        r.say(prompt)
    return s


def set_models(sid, models):
    """Replace an agent's models (priority order). A working agent uses them from its next model call; switching
    to or from Claude Code changes its engine, which waits until it is idle. Raises ValueError with the reason."""
    try:
        entries = providers.clean_entries(models)
        chain = providers.chain(entries)
    except providers.ProviderError as e:
        raise ValueError(str(e))
    with grants_lock:
        r = runner_for(sid)
        if r is None:
            raise ValueError("this agent was deleted or its provider is unknown")
        cls = runner_class(chain)
        with r.lock:   # a turn starts under this lock: busy cannot change while the engine is swapped
            if type(r) is not cls and r.busy:
                raise ValueError("adding or removing Claude Code changes how the agent runs: stop it first")
            r.session.meta.update(provider=entries[0]["provider"], model=entries[0]["model"], models=entries)
            r.session.save_meta()
            if type(r) is cls:
                r.chain, r.cool = chain, {}
                if not r.busy:
                    r.provider = chain[0]
            else:
                r.rest()
                runners[sid] = cls(r.session, chain[0], r.session.meta.get("root"), chain=chain)
    return entries


def set_grants(sid, grants):
    """Replace an active agent's access (applies to its next action). Raises ValueError with the reason."""
    with grants_lock:
        return _set_grants(sid, grants)


def _set_grants(sid, grants):
    r = runner_for(sid)
    if r is None:
        raise ValueError("this agent was deleted or its provider is unknown")
    clean = _checked_grants(grants)
    r.session.meta["grants"] = clean
    r.session.save_meta()
    r.session.emit("access", data={"grants": clean})
    return clean


def _checked_grants(grants):
    if not isinstance(grants, list):
        raise ValueError("grants must be a list")
    clean = []
    for g in grants:
        if not isinstance(g, dict):
            raise ValueError("each grant is {path, mode}")
        try:
            ok = tools.check_grant(g.get("path") or "", g.get("mode"))
        except tools.ToolError as e:
            raise ValueError(str(e))
        clean.append(ok)
    return tools.normalize_grants(clean)


def set_gates(sid, gates):
    """Checks every task of this agent must pass before it counts as done (lint, type check, tests): commands."""
    s = events.get(sid)
    if s is None or s.meta.get("closed"):
        raise ValueError("this agent was deleted")
    if not isinstance(gates, list) or not all(isinstance(g, str) for g in gates):
        raise ValueError("gates must be a list of commands")
    clean = [g.strip()[:500] for g in gates if g.strip()][:10]
    s.meta["gates"] = clean
    s.meta["gate_results"] = {k: v for k, v in (s.meta.get("gate_results") or {}).items() if k in clean}
    s.save_meta()
    r = runners.get(sid)
    if r is not None:
        r.brief_version += 1
    return clean


def set_repos(sid, repo, perms):
    """What the agent may do on one GitHub repo (owner/name) without asking: {push, force, prs, issues}; nothing true
    = no access. Applies to its next command."""
    s = events.get(sid)
    if s is None or s.meta.get("closed"):
        raise ValueError("this agent was deleted")
    if not isinstance(repo, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ValueError("repo must be owner/name")
    if not isinstance(perms, dict) or any(k not in tools.REPO_PERMS or not isinstance(v, bool) for k, v in perms.items()):
        raise ValueError("perms are true/false for: %s" % ", ".join(tools.REPO_PERMS))
    clean = {k: True for k, v in perms.items() if v}
    if clean.get("force") and not clean.get("push"):
        raise ValueError("force push needs push")
    repos = dict(s.meta.get("repos") or {})
    if clean:
        repos[repo.lower()] = clean
    else:
        repos.pop(repo.lower(), None)
    s.meta["repos"] = repos
    s.save_meta()
    r = runners.get(sid)
    if r is not None:
        r.brief_version += 1   # told before its next step
    return repos


def title_of(sid):
    """An agent's name (None: deleted or unknown)."""
    s = events.get(sid)
    if s is None or s.meta.get("closed"):
        return None
    return s.meta.get("title") or sid


def apply_seat(sid):
    """Apply a seat change to the running agent: root, access grants, brief bump."""
    r = runner_for(sid)
    if r is None:
        return
    seat = org.seat_of(sid)
    grants = []
    if seat:
        project = org.project_of(sid)
        root = project.get("root") if project else None
        if root:
            r.session.meta["root"] = root
        grants = org.access_for(sid)
        # legacy roles with no group: keep old root-wide grant behavior
        role = org.role_of(sid) or {}
        if not grants and not role.get("group"):
            perms = org.permissions_of(sid)
            if root and "write" in perms:
                grants = [{"path": root, "mode": "rw"}]
            elif root and "read" in perms:
                grants = [{"path": root, "mode": "ro"}]
    set_grants(sid, grants)
    r.brief_version += 1


GROUP_PROMPTS = {
    "planning": (
        "You are a planning agent. Job: turn the project description into clear tasks for the right roles. "
        "You can see: only the project description and an overview of roles (name, description, group). "
        "You cannot see: files, task lists, requirements, messages, or code. You cannot edit or suggest description changes. "
        "Tools: create_task (create a task for a role) and my_seat. "
        "Work is accepted when alignment approves the tasks you created (approval). "
        "You cannot stop until your work is accepted."
    ),
    "alignment": (
        "You are an alignment agent. Job: keep the project in line with its description. Approve every task before it opens or is delegated, "
        "approve every finished code change before it counts as done, and handle cross-project requests. "
        "You can see: the project description, laws/tests, and code (read). You cannot see or change docs beyond reading needs, and you cannot write code/docs. "
        "Tools: approve/reject tools; bash only for the project check command. "
        "Work is accepted by recording your approval/rejection decisions; finished code counts only after you approve and the project check command passes (check command/gate). "
        "You cannot stop until your work is accepted."
    ),
    "spec": (
        "You are a spec agent (laws & tests writer). Job: write the laws and then the tests from the description. "
        "You can see: the project description and laws/tests. You cannot see or change code or docs. "
        "Tools: read/search files in scope; write/edit only in your law/test layers; bash only for test-kind commands. "
        "Work is accepted when your laws/tests are approved and required checks/gates pass (approval, check command, gate). "
        "You cannot stop until your work is accepted."
    ),
    "code": (
        "You are a code agent. Job: write code that satisfies the approved tasks and passes the checks. "
        "You can see: the project description, laws/tests, and code. You cannot see or change docs, and you cannot change laws/tests. "
        "Tools: read/search files in scope; write/edit only in code; bash for build/test commands needed for the work. "
        "Work is accepted when alignment approves the finished change and the project check command/gate passes (approval, check command, gate). "
        "You cannot stop until your work is accepted."
    ),
    "docs": (
        "You are a docs agent. Job: write human-readable Markdown documentation, last. "
        "You can see: the project description, laws/tests, code, and docs. You cannot change code, laws, or tests. "
        "Tools: read/search files in scope; write/edit only Markdown docs. "
        "Work is accepted when your docs are approved and any required checks/gates pass (approval, gate). "
        "You cannot stop until your work is accepted."
    ),
}

CLEANUP_PROMPT = (
    "You are a cleanup agent. Job: clean up an existing project without changing its behavior. "
    "You can see: all project files. You work alone outside the normal groups and are deleted after the run. "
    "Tools: the file/read/search/edit tools given to you and bash; use baseline_add to record frozen baseline commands from the pristine tree. "
    "Work is accepted only when the gate reports no problems for the whole project and every baseline command run on the working tree matches the frozen pristine result byte-identically (exit code, stdout, stderr); the baseline becomes the project's check command (check command, gate). "
    "You cannot stop until your work is accepted."
)

DRAFT_PROMPT = (
    "You are a description-draft agent. Job: draft a project description from the cleaned files for the user to edit and save. "
    "You can see: the cleaned project files and the current draft/description. You cannot change project code. "
    "Tools: the read/search tools given to you and the description draft tool. "
    "Work is accepted only when the user saves the description (approval). "
    "You cannot stop until your work is accepted."
)

def org_brief(sid):
    """Text appended to brief_text for an org agent: seat, permissions, desk, tasks, how to work."""
    agent_rec = org.load()["agents"].get(sid)
    if not agent_rec:
        return ""
    seat = org.seat_of(sid)
    if not seat:
        return "[glance] You are not seated at a desk."
    role = org.role_of(sid) or {}
    project = org.project_of(sid)
    desk = org.load()["desks"].get(seat["desk"]) if seat.get("desk") else None
    group = role.get("group")

    lines = []
    base = GROUP_PROMPTS.get(group)
    if base:
        lines.append("[glance] " + base)
    desc = (role.get("description") or "").strip()
    if desc:
        lines.append("[glance] Your role: %s" % desc)
    ident = ""
    try:
        s = events.get(sid)
        if s is not None:
            ident = (s.meta.get("identity") or "").strip()
    except Exception:
        ident = ""
    if ident:
        lines.append("[glance] Your identity:\n%s" % ident)

    if group == "planning":
        if project:
            lines.append("[glance] Project description:\n%s" % (project.get("description") or "(empty)"))
        roles = []
        for r in org.load().get("roles", {}).values():
            roles.append("%s (%s): %s" % (r.get("name", ""), r.get("group", ""), r.get("description", "")))
        if roles:
            lines.append("[glance] Roles overview:\n- " + "\n- ".join(sorted(roles)))
        return "\n".join(lines)

    # existing seat/task/desk lines
    lines.append("[glance] You are seated as %s." % (role.get("name") or "unknown role"))
    if desk:
        lines.append("[glance] Desk: %s" % desk.get("name", ""))
    if project:
        lines.append(
            "[glance] Project: %s — %s (root: %s)"
            % (
                project.get("name", ""),
                project.get("description", ""),
                project.get("root") or "(not set)",
            )
        )
    perms = org.permissions_of(sid)
    if perms:
        lines.append(
            "[glance] Your permissions: %s"
            % "; ".join(
                org.PERMISSION_TEXT.get(p, p) for p in org.PERMISSIONS if p in perms
            )
        )
    group_rules = {
        "alignment": "alignment: approve/reject tasks and results; bash only the project check command; no code/docs writes.",
        "spec": "spec: write laws/tests only; bash only test-kind commands; no code/docs writes.",
        "code": "code: implement code to satisfy approved tasks and checks; no laws/tests/docs writes.",
        "docs": "docs: write Markdown docs only; read code/tests/laws.",
    }
    if group in group_rules:
        lines.append("[glance] Group rules: %s" % group_rules[group])
    mates = org.desk_mates(sid)
    if mates:
        lines.append(
            "[glance] Desk mates: %s" % ", ".join(filter(None, map(title_of, mates)))
        )
    tasks = org.tasks_of(sid)
    if tasks:
        t = tasks[0]
        lines.append(
            "[glance] Your accepted task: %s — %s — %s"
            % (t["id"], t.get("title", ""), t.get("text", ""))
        )
        failing = [x for x in (t.get("tests") or []) if not x.get("ok")]
        if failing:
            lines.append(
                "[glance] Failing tests: %s"
                % "; ".join(
                    "%s: %s" % (x["name"], (x.get("output") or "").strip()[:500])
                    for x in failing
                )
            )
    else:
        opens = org.open_tasks(sid)
        if opens:
            lines.append(
                "[glance] Open tasks for your role: %s"
                % "; ".join("%s %s" % (t["id"], t.get("title", "")) for t in opens[:20])
            )
    lines.append(
        "[glance] How to work: accept one task with accept_task before working on it, message desk mates with "
        "message, finish with finish_task (the project's tests must pass)."
    )
    return "\n".join(lines)

def duplicate(agent_id):
    """A new idle agent copying root/provider/model/identity/title (+ " copy"), models and gates; no tasks, no history."""
    s = events.get(agent_id)
    if s is None or s.meta.get("closed"):
        raise ValueError("this agent was deleted")
    meta = s.meta
    title = (meta.get("title") or agent_id) + " copy"
    ns = start(
        meta.get("root"),
        meta.get("provider"),
        meta.get("model"),
        None,
        title,
        meta.get("identity") or None,
    )
    if meta.get("models"):
        ns.meta["models"] = meta["models"]
    if meta.get("gates"):
        ns.meta["gates"] = list(meta["gates"])
    ns.save_meta()
    org_agent = org.load()["agents"].get(agent_id)
    if org_agent:
        org.add_agent(
            ns.id,
            roles=list(org_agent.get("roles", [])),
            parent=None,
            keep_memory=bool(org_agent.get("keep_memory")),
        )
    return {"id": ns.id}


_nudged = {}   # sid -> (what, time) of the last nudge


def _nudge(r, sid, what, text):
    """Say `text` to an idle on-duty agent, at most once per 10 minutes for the same `what`."""
    last = _nudged.get(sid)
    if last and last[0] == what and time.time() - last[1] < 600:
        return
    _nudged[sid] = (what, time.time())
    r.say(text)


def dispatch():
    """Nudge every on-duty org agent: continue its task, take an open one, or move to a seat that has one."""
    for sid in org.agents_on_duty():
        r = runner_for(sid)
        if r is None or r.busy:
            continue
        if r.open_requests():
            continue
        try:
            accepted = org.tasks_of(sid)
            if accepted:
                t = accepted[0]
                _nudge(r, sid, "task:" + t["id"],
                    "[glance] Go on with your task %s: %s."
                    % (t["id"], t.get("title", "")))
                continue
            seat = org.seat_of(sid)
            if seat:
                role = org.role_of(sid)
                project = org.project_of(sid)
                if role and project:
                    group = role.get("group")
                    if group == "planning":
                        desc = (project.get("description") or "").strip()
                        tasks = [t for t in org.load().get("tasks", {}).values() if t.get("project") == project["id"]]
                        if desc and not tasks:
                            _nudge(r, sid, "plan:" + project["id"],
                                "[glance] Project has a description but no tasks yet. Create tasks for roles by name.")
                            continue
                        # after a request is approved: wake planning to turn it into tasks
                        approved_reqs = [t for t in tasks if t.get("kind") == "request" and t.get("state") == "done"]
                        if desc and approved_reqs:
                            _nudge(r, sid, "planreq:" + approved_reqs[-1]["id"],
                                "[glance] An approved request needs planning. Create tasks for roles by name.")
                            continue
                    if org.open_tasks(role["id"], project["id"]):
                        _nudge(r, sid, "open:" + role["id"],
                            "[glance] Your role has open tasks: accept one with accept_task and work on it.")
                        continue
            res = org.auto_switch(sid)
            if res:
                apply_seat(sid)
                role = org.role_of(sid)
                project = org.project_of(sid)
                _nudge(r, sid, "moved:" + res["seat"],
                    "[glance] You moved to seat %s as %s (%s): accept one of its open tasks."
                    % (
                        res["seat"],
                        role["name"] if role else "?",
                        project["name"] if project else "?",
                    ))
        except Exception as e:  # logged, never raised
            print("org dispatch %s: %s: %s" % (sid, type(e).__name__, e), flush=True)


_watching_org = False


def watch_org():
    """dispatch() every 20 s for on-duty org agents. Started once per process."""
    global _watching_org
    if _watching_org:
        return
    _watching_org = True

    def loop():
        while True:
            try:
                dispatch()
            except Exception as e:  # one agent's trouble must not stop the watcher
                print("org watch: %s: %s" % (type(e).__name__, e), flush=True)
            time.sleep(20)

    threading.Thread(target=loop, daemon=True, name="glance-org").start()


def set_can_task(sid, to):
    """Which agents this one may give tasks to (the user decides): a list of agent ids."""
    s = events.get(sid)
    if s is None or s.meta.get("closed"):
        raise ValueError("this agent was deleted")
    if not isinstance(to, list) or not all(isinstance(x, str) for x in to):
        raise ValueError("to must be a list of agent ids")
    clean = []
    for x in to:
        if x == sid:
            raise ValueError("an agent gives tasks to others, not to itself")
        if title_of(x) is None:
            raise ValueError("there is no agent %s" % x)
        if x not in clean:
            clean.append(x)
    s.meta["can_task"] = clean
    s.save_meta()
    r = runners.get(sid)
    if r is not None:
        r.brief_version += 1   # told before its next step
    return clean


def set_deadline(sid, minutes, add=False):
    """Let the agent work only so long: it is stopped `minutes` from now (add=True: that much more than its current
    limit). 0 = no limit. The limit belongs to one stint of work: it is gone once the agent stops."""
    r = runner_for(sid)
    if r is None:
        raise ValueError("this agent was deleted")
    if isinstance(minutes, bool) or not isinstance(minutes, (int, float)) or not 0 <= minutes <= 24 * 60:
        raise ValueError("minutes must be a number from 0 to 1440")
    with r.lock:
        meta = r.session.meta
        if not minutes:
            meta.pop("deadline", None)
        else:
            base = meta.get("deadline") if add and meta.get("deadline") else time.time()
            meta["deadline"] = round(base + minutes * 60)
        r.brief_version += 1   # (told to the agent before its next step)
        r.session.save_meta()
        return meta.get("deadline")


def min_time_task(r):
    """The open task with a minimum work time that it is on (or will be on next): (number, task), or (None, None)."""
    tasks = r.session.meta.get("tasks") or []
    open_ = [(i + 1, t) for i, t in enumerate(tasks) if t.get("state") in ("todo", "doing", "redo")]
    on = next(((n, t) for n, t in open_ if t.get("state") == "doing"), open_[0] if open_ else (None, None))
    return on if on[1] is not None and on[1].get("min_minutes") else (None, None)


def keep_at_it(r, now, dt):
    """A task the user wants worked on for a while: count the time the agent works on it, and start the agent again
    when it stopped before that time is up (not after the user's Stop or a time limit)."""
    n, t = min_time_task(r)
    if t is None:
        return
    if r.busy:
        t["worked"] = (t.get("worked") or 0) + dt
        if now - getattr(r, "worked_saved", 0) > 15:
            r.worked_saved = now
            r.session.save_meta()
    elif not r.stopping and 0 < (t.get("worked") or 0) < t["min_minutes"] * 60:   # (it had started on it: never the first start)
        if now - getattr(r, "kept_at", 0) < 30:   # (at most every 30 s)
            return
        r.kept_at = now
        left = max(1, round(t["min_minutes"] - (t.get("worked") or 0) / 60))
        r.session.emit("continue", icon="start", detail="task %d needs about %d more minutes of work: going on" % (n, left))
        r.begin("[glance] Task %d must be worked on for about %d more minutes before it can be done. %s\n%s"
                % (n, left, MORE_WORK, r.go_on()))


_watching = False


def watch_deadlines():
    """Stop agents whose time is up, and keep agents at tasks that must be worked on for a while (every second).
    Started once per process (two watchers would count work time twice)."""
    global _watching
    if _watching:
        return
    _watching = True

    def loop():
        last = time.time()
        while True:
            now = time.time()
            dt, last = now - last, now
            for r in list(runners.values()):
                try:
                    keep_at_it(r, now, dt)
                except Exception as e:   # one agent's trouble must not stop the watcher
                    print("keep_at_it: %s: %s" % (type(e).__name__, e), flush=True)
                d = r.session.meta.get("deadline")
                if d and now >= d:
                    with r.lock:
                        r.session.meta.pop("deadline", None)
                        busy = r.busy
                        r.times_up = busy
                    r.session.save_meta()
                    if busy:
                        r.stop()
            time.sleep(1)
    threading.Thread(target=loop, daemon=True, name="glance-deadlines").start()


def set_group(sid, group):
    """Which group the agent is listed under in the agents bar ("" = none)."""
    s = events.get(sid)
    if s is None or s.meta.get("closed"):
        raise ValueError("this agent was deleted")
    if not isinstance(group, str):
        raise ValueError("group must be text")
    group = " ".join(group.split())[:40]
    if group:
        s.meta["group"] = group
    else:
        s.meta.pop("group", None)
    s.save_meta()
    return group


def set_brief(sid, identity=None, tasks=None, title=None, no_questions=None):
    r = runner_for(sid)
    if r is None:
        raise ValueError("this agent was deleted")
    if tasks is not None and not isinstance(tasks, list):
        raise ValueError("tasks must be a list")
    if no_questions is not None and not isinstance(no_questions, bool):
        raise ValueError("no_questions must be true or false")
    r.set_brief(identity, tasks, title, no_questions)
    return {"identity": r.session.meta.get("identity", ""), "tasks": r.session.meta.get("tasks", []), "title": r.session.meta.get("title")}


def set_schedules(sid, items):
    r = runner_for(sid)
    if r is None:
        raise ValueError("this agent was deleted")
    with r.lock:
        r.session.meta["schedules"] = schedule.clean(items, r.session.meta.get("schedules") or [])
        r.session.save_meta()
    return r.session.meta["schedules"]


def set_commands(sid, program=None, mode=None, default=None):
    """Which programs the agent may run (set on the map like file access): one program's mode ("allow" / "ask" /
    "deny"; "inherit" = back to the default), and/or the default for programs not set. Applies to its next command."""
    r = runner_for(sid)
    if r is None:
        raise ValueError("this agent was deleted")
    if default is not None and default not in tools.COMMAND_MODES:
        raise ValueError("default must be one of allow, ask, deny")
    if program is not None:
        if not isinstance(program, str) or not program.strip() or "/" in program or len(program) > 100:
            raise ValueError("program must be a program name, like git")
        if mode not in tools.COMMAND_MODES + ("inherit",):
            raise ValueError("mode must be one of allow, ask, deny, inherit")
    with r.lock:
        rules = r.session.meta.setdefault("commands", {"default": "allow", "programs": {}})
        rules.setdefault("programs", {})
        if default is not None:
            rules["default"] = default
        if program is not None:
            if mode == "inherit":
                rules["programs"].pop(program.strip(), None)
            else:
                rules["programs"][program.strip()] = mode
        r.session.save_meta()
        return {"default": rules.get("default", "allow"), "programs": dict(rules["programs"])}


def run_schedule(sid, sch):
    """Start a scheduled run: its task is open again and the agent gets to work. False while it is busy."""
    r = runner_for(sid)
    if r is None:
        raise ValueError("its provider is unknown")
    if r.busy:
        return False
    tasks = [t for t in r.session.meta.get("tasks") or [] if t.get("schedule") != sch["id"]]
    r.session.meta["tasks"] = tasks + [{"text": sch["text"], "state": "todo", "schedule": sch["id"]}]
    r.brief_version += 1
    r._tasks_changed("schedule")
    return r.begin("[glance] Scheduled run, %s. Task %d:\n%s" % (time.strftime("%Y-%m-%d %H:%M"), len(tasks) + 1, sch["text"])) is True


def set_triggers(sid, items):
    """The agent's file triggers (triggers.py), replaced as a whole."""
    from glance import triggers
    r = runner_for(sid)
    if r is None:
        raise ValueError("this agent was deleted")
    with r.lock:
        r.session.meta["triggers"] = triggers.clean(items, r.session.meta.get("triggers") or [], r.session.meta.get("grants") or [])
        r.session.save_meta()
    return r.session.meta["triggers"]


def run_trigger(sid, trig, due):
    """A watched file changed: the trigger's text becomes a task and the agent gets to work. False while it is busy
    (the change waits until it is free)."""
    r = runner_for(sid)
    if r is None:
        raise ValueError("its provider is unknown")
    if r.busy:
        return False
    tasks = [t for t in r.session.meta.get("tasks") or [] if t.get("trigger") != trig["id"]]
    r.session.meta["tasks"] = tasks + [{"text": trig["text"], "state": "todo", "trigger": trig["id"]}]
    r.brief_version += 1
    r._tasks_changed("trigger")
    changed = "\n".join("- " + p for p in due.get("changed") or []) or "- " + trig["path"]
    signal = trig.get("signal") or "changed"
    return r.begin("[glance] Signal: %s emitted \"%s\"%s. Behind it:\n%s\nTask %d:\n%s" % (
        trig["path"], signal, " (caused by another agent)" if due.get("by") else "", changed, len(tasks) + 1, trig["text"])) is True


def review(sid, number, accept, feedback="", check=None):
    r = runner_for(sid)
    if r is None:
        raise ValueError("this agent was deleted")
    try:
        number = int(number)
    except (TypeError, ValueError):
        raise ValueError("number must be a task number")
    return r.review(number, bool(accept), feedback, check if isinstance(check, str) else None)


def close(sid):
    """Delete an agent: stop it and release its access and claims (it stops counting anywhere)."""
    with grants_lock:
        r = runners.pop(sid, None)
        s = r.session if r else events.get(sid)
    if s is None or s.meta.get("closed"):
        return False
    if r:
        r.stop()
    s.meta["grants"] = []
    s.meta["claims"] = []
    s.meta.pop("running", None)
    s.meta["closed"] = True
    try:
        s.save_meta()
        s.emit("access", data={"grants": [], "closed": True})
    except OSError:
        pass   # its folder is gone; it is removed either way
    return True


def resume_all():
    """After a restart of glance: agents that were working go on where they were (called once by server.main)."""
    for s in agent_sessions():
        run = s.meta.get("running")
        if not run:
            continue
        try:
            _resume(s, run)
        except Exception as e:   # one broken agent must not keep the others from going on
            s.emit("error", detail="could not go on after the restart: %s: %s" % (type(e).__name__, e))


def _resume(s, run):
    waiting = {q["id"] for q in s.meta.get("requests") or [] if q["state"] == "open" and not q.get("harness")}
    for q in s.meta.get("requests") or []:
        if q["state"] == "open" and q.get("harness"):   # glance asks again if it still needs to
            q.update(state="answered", payload={}, at=time.time())
    for e in s.open_events():
        if e.get("id") not in waiting:
            s.emit(e["kind"], "end", agent=e.get("agent", "main"), id=e.get("id"), exit=1, data={"output": "glance was restarted"})
    n = run.get("resumes", 0) + 1
    r = runner_for(s.id)
    if r is None or n > rounds.MAX_RESUMES:
        why = "its provider is unknown" if r is None else "glance restarted %d times without a finished round" % run["resumes"]
        for q in s.meta.get("requests") or []:
            if q["state"] == "open":
                q.update(state="answered", payload={}, at=time.time())
                s.emit(q["kind"], "end", agent=q["agent"], id=q["id"], data={"decision": "deny", "withdrawn": True})
        s.meta.pop("running", None)
        s.save_meta()
        s.emit("error", detail="did not go on after the restart: " + why)
        s.emit("done", detail=why, exit=1)
        return
    said = [e["detail"][:1000] for e in s.events if e["kind"] == "say" and e.get("detail")][-5:]
    text = ("[glance] glance was restarted while you worked. Your last message was:\n%s\n\n%sCheck what is already done before you repeat "
            "anything.\n%s" % (run.get("prompt", "")[:6000], "What you said last:\n%s\n\n" % "\n---\n".join(said) if said else "", r.go_on()))
    until = run.get("until")
    r.begin(text, resumes=n, waiting=bool(run.get("waiting")), until=until if until and until > time.time() else None)


def _answer_handler(session, ev, payload):
    r = runner_for(session.id)
    return bool(r and r.answer(ev, payload))


server.answer_handlers.append(_answer_handler)
