import os
import pathlib
import tempfile
import threading
import time
import unittest

from glance.providers import Reply


def call(name, **args):
    call.n += 1
    return Reply(None, [{"id": "c%d" % call.n, "name": name, "args": args}])


call.n = 0


class Scripted:
    """Stands in for a model: returns the scripted replies in order and records what it was sent."""
    model = "scripted"

    def __init__(self, replies):
        self.replies, self.seen = list(replies), []

    def chat(self, messages, tools):
        self.seen.append((list(messages), [t["name"] for t in tools]))
        return self.replies.pop(0) if self.replies else Reply("nothing left")


class AgentLoop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GLANCE_STATE"] = os.path.join(self.tmp.name, "state")
        self.root = pathlib.Path(self.tmp.name, "proj")
        self.root.mkdir()
        from glance import agent, events, rounds
        events._sessions.clear()
        agent.runners.clear()   # agents of earlier tests must not count as "active"
        self.agent, self.events = agent, events
        self.rounds, self.waits = rounds, (rounds.ANSWER_QUIET, rounds.RETRY_WAITS)
        rounds.ANSWER_QUIET, rounds.RETRY_WAITS = 0.1, (0.05, 0.05, 0.05)

    def tearDown(self):
        self.rounds.ANSWER_QUIET, self.rounds.RETRY_WAITS = self.waits
        for r in list(self.agent.runners.values()):
            r.stop()
        time.sleep(0.05)
        self.tmp.cleanup()

    def run_script(self, replies, answers):
        """Run one turn with a scripted model; `answers` maps gate/ask kind -> payload given when it opens."""
        s = self.events.create({"title": "t", "root": str(self.root), "dead_code_gate": False})
        s.emit("start", data=s.meta)
        prov = Scripted(replies)
        r = self.agent.Runner(s, prov, str(self.root))
        self.agent.runners[s.id] = r
        done = threading.Event()

        def answerer():
            seen = set()
            while not done.is_set():
                for ev in s.open_events():
                    if ev["kind"] in answers and ev["id"] not in seen:
                        seen.add(ev["id"])
                        self.assertTrue(r.answer(ev, answers[ev["kind"]]))
                time.sleep(0.02)
        t = threading.Thread(target=answerer, daemon=True)
        t.start()
        self.assertTrue(r.say("build calc"))
        for _ in range(500):
            if s.events[-1]["kind"] == "done":
                break
            time.sleep(0.02)
        done.set()
        return s, prov

    def test_full_turn(self):
        replies = [
            call("plan", steps=[{"text": "write calc", "state": "doing"}, {"text": "test", "state": "todo"}]),
            call("write", path="calc.py", content="def add(a, b):\n    return a + b\n"),
            call("write", path="test_calc.py", content="import unittest\nfrom calc import add\n\n"
                 "class T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"),
            call("bash", command="python3 -m unittest test_calc"),
            call("bash", command="rm -rf build"),
            call("ask_user", question="Deploy?", options=["Yes", "No"]),
            call("spawn_subagent", task="review calc.py", role="review"),
            call("read", path="calc.py"),                         # subagent
            Reply("PASS: add works, test passes"),               # subagent final
            Reply("Added add() with a passing test."),           # main final
        ]
        s, prov = self.run_script(replies, {"gate": {"decision": "deny"}, "ask": {"answer": "No"}})
        ev = s.events
        kinds = [e["kind"] for e in ev]
        self.assertEqual(kinds[0], "start")
        self.assertEqual(kinds[-1], "done")
        self.assertEqual(ev[-1].get("exit"), 0)
        self.assertIn("plan", kinds)
        # created file uses the "new file" icon, relative path as target
        w = [e for e in ev if e["kind"] == "write" and e.get("phase") == "start"]
        self.assertEqual([(e["target"], e["icon"]) for e in w], [("calc.py", "write-new"), ("test_calc.py", "write-new")])
        wend = [e for e in ev if e["kind"] == "write" and e.get("phase") == "end"]
        self.assertEqual(wend[0]["data"]["adds"], 2)
        # the test really ran and was counted
        tend = [e for e in ev if e["kind"] == "test" and e.get("phase") == "end"]
        self.assertEqual((tend[0]["exit"], tend[0]["data"]["passed"], tend[0]["data"]["failed"]), (0, 1, 0))
        # one-way door: gate opened, denied, command never ran
        gate = [e for e in ev if e["kind"] == "gate"]
        self.assertEqual([g.get("phase") for g in gate], ["start", "end"])
        self.assertEqual(gate[1]["data"]["decision"], "deny")
        self.assertFalse(any(e["kind"] == "run" and "rm -rf" in (e.get("target") or "") for e in ev))
        # question answered
        ask = [e for e in ev if e["kind"] == "ask"]
        self.assertEqual(ask[1]["data"]["answer"], "No")
        # review subagent: its own agent id, its read is attributed to it, verdict parsed
        rev = [e for e in ev if e["kind"] == "review"]
        sub = rev[0]["data"]["agent"]
        self.assertTrue(any(e["kind"] == "explore" and e["agent"] == sub for e in ev))
        self.assertEqual(rev[1]["data"]["verdict"], "PASS")
        # wait-model pairs around every model call
        self.assertEqual(sum(1 for e in ev if e["kind"] == "wait-model" and e.get("phase") == "start"), len(prov.seen))
        # what the model got back
        main_msgs = prov.seen[-1][0]
        results = [str(m["content"]) for m in main_msgs if m["role"] != "system"]   # answers come with the next step or round
        self.assertTrue(any("denied" in t for t in results))
        self.assertTrue(any("the user answered: No" in t for t in results))
        self.assertTrue(any(t.startswith("Subagent report:\nPASS") for t in results))
        # subagents get neither spawn_subagent nor ask_user
        sub_tools = prov.seen[7][1]
        self.assertNotIn("spawn_subagent", sub_tools)
        self.assertNotIn("ask_user", sub_tools)
        self.assertEqual((self.root / "calc.py").read_text(), "def add(a, b):\n    return a + b\n")

    def test_approved_gate_runs_command(self):
        (self.root / "build").mkdir()
        s, _ = self.run_script([call("bash", command="rm -rf build"), call("wait_for_user"), Reply("waiting"),
                                call("bash", command="rm -rf build"), Reply("cleaned")], {"gate": {"decision": "approve"}})
        self.assertFalse((self.root / "build").exists())
        self.assertEqual([e for e in s.events if e["kind"] == "gate"][1]["data"]["decision"], "approve")

    def test_failed_test_raises_error_and_bad_tool_is_reported(self):
        (self.root / "test_x.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.fail()\n")
        s, prov = self.run_script([call("bash", command="python3 -m unittest test_x"), call("teleport", x=1), Reply("gave up")], {})
        tend = [e for e in s.events if e["kind"] == "test" and e.get("phase") == "end"][0]
        self.assertEqual((tend["exit"], tend["data"]["failed"]), (1, 1))
        self.assertTrue(any(e["kind"] == "error" and "tests failed" in e["detail"] for e in s.events))
        self.assertIn("unknown tool", [m for m in prov.seen[-1][0] if m["role"] == "tool"][-1]["content"])

    def test_small_model_slips_are_rescued_and_said(self):
        """A tool call written as text, with a near-miss tool name and argument name, still runs; the model is told
        what was taken as what; the rescue is counted; a call repeated with the same result gets a loop warning."""
        (self.root / "notes.txt").write_text("hello\n")
        text_call = Reply('```json\n{"name": "read_file", "arguments": {"file_path": "notes.txt"}}\n```')
        same = lambda: call("read", path="notes.txt")
        s, prov = self.run_script([text_call, same(), same(), Reply("read it")], {})
        reads = [e for e in s.events if e["kind"] == "explore" and e.get("phase") == "start"]
        self.assertEqual([e["target"] for e in reads], ["notes.txt"] * 3)
        tool_msgs = [m for m in prov.seen[-1][0] if m["role"] == "tool"]
        self.assertIn("read_file was taken as read", tool_msgs[0]["content"])
        self.assertIn("hello", tool_msgs[0]["content"])
        self.assertIn("exact call 3 times", tool_msgs[2]["content"])
        self.assertTrue(any(e["kind"] == "loop" for e in s.events))
        self.assertTrue(any((e.get("data") or {}).get("rescued") == 1 for e in s.events if e["kind"] == "wait-model"))
        self.assertFalse(any(e["kind"] == "say" and "read_file" in (e.get("detail") or "") for e in s.events))

    def test_stop_during_model_call_never_opens_a_gate(self):
        """Stop while the model is thinking; its reply asks for a one-way command: nothing may run or hang."""
        (self.root / "build").mkdir()

        class Slow:
            model = "slow"

            def chat(self, m, t):
                time.sleep(3)
                return call("bash", command="rm -rf build")
        s = self.events.create({"root": str(self.root)})
        s.emit("start")
        r = self.agent.Runner(s, Slow(), str(self.root))
        r.say("clean")
        time.sleep(0.2)
        t0 = time.time()
        r.stop()
        for _ in range(100):
            if s.events[-1]["kind"] == "done":
                break
            time.sleep(0.05)
        self.assertLess(time.time() - t0, 1.5)   # well before the 3 s model call would have returned
        self.assertEqual(s.events[-1]["kind"], "done")
        self.assertFalse(any(e["kind"] == "gate" for e in s.events))
        self.assertTrue((self.root / "build").exists())
        # Stop does not wait for the slow model: done comes before the reply would have
        stop_done = [e for e in s.events if e["kind"] == "done"][0]
        self.assertEqual(stop_done["exit"], 1)
        self.assertIn("stopped", stop_done["detail"])
        # the abandoned reply never entered the history (no unanswered tool call)
        msgs = r.main.messages
        self.assertEqual(msgs[-1]["role"], "user")
        # and the session takes the next message right away
        self.assertTrue(r.say("again"))
        r.stop()
        for _ in range(100):
            if sum(1 for e in s.events if e["kind"] == "done") == 2:
                break
            time.sleep(0.05)
        time.sleep(3.2)   # let the abandoned model calls finish before the temp dir goes

    def test_stop_while_gate_open_denies_it(self):
        (self.root / "build").mkdir()
        s = self.events.create({"root": str(self.root)})
        s.emit("start")
        r = self.agent.Runner(s, Scripted([call("bash", command="rm -rf build"), Reply("x")]), str(self.root))
        r.say("clean")
        for _ in range(100):
            if any(e["kind"] == "gate" for e in s.events):
                break
            time.sleep(0.02)
        r.stop()
        for _ in range(100):
            if s.events[-1]["kind"] == "done":
                break
            time.sleep(0.02)
        gates = [e for e in s.events if e["kind"] == "gate"]
        self.assertEqual(gates[-1]["data"]["decision"], "deny")
        self.assertTrue((self.root / "build").exists())

    def test_daily_quota_is_waited_for_not_retried(self):
        from glance.providers import ProviderError
        calls = []

        class Quota:
            model = "x"

            def chat(self, m, t):
                calls.append(1)
                raise ProviderError("openrouter: HTTP 429 Rate limit exceeded: free-models-per-day", retry=True)
        s = self.events.create({"root": str(self.root)})
        s.emit("start")
        r = self.agent.Runner(s, Quota(), str(self.root))
        r.say("hi")
        for _ in range(100):
            if s.events[-1].get("icon") == "wait-host":
                break
            time.sleep(0.02)
        self.assertGreater(s.events[-1]["data"]["until"], time.time() + 3000)
        r.stop()
        for _ in range(100):
            if s.events[-1]["kind"] == "done":
                break
            time.sleep(0.02)
        self.assertEqual(len(calls), 1)
        self.assertEqual(s.events[-1]["exit"], 1)

    def test_claims_ask_share_release_deny(self):
        """Files are claimed on read (if free) or write; editing a file another agent claimed asks it first."""
        import json as _json
        from glance import providers, tools

        class Decider:
            model = "x"

            def __init__(self):
                self.decision = "share"
                self.asked = []

            def chat(self, messages, tools_):
                if not tools_:                     # a claim question
                    self.asked.append(messages[-1]["content"])
                    return Reply(_json.dumps({"decision": self.decision, "reason": "because"}) if self.decision else "hmm")
                return Reply("ok")
        deciders = {}
        real_get = providers.get
        providers.get = lambda name, model=None: deciders.setdefault(name, Decider())
        try:
            work = self.root / "w"
            work.mkdir()
            f = work / "f.py"
            f.write_text("x = 1\n")
            A = self.agent.start(None, "pa", None, None, "alpha")
            B = self.agent.start(None, "pb", None, None, "beta")
            for s in (A, B):   # overlapping write access is fine now: claims decide per file
                s.meta["dead_code_gate"] = False
                self.agent.set_grants(s.id, [{"path": str(work), "mode": "rw"}])
            ra, rb = self.agent.runners[A.id], self.agent.runners[B.id]
            ca, cb = self.agent.Claims(ra, "main"), self.agent.Claims(rb, "main")
            ctx_b = tools.Ctx(B, "main", work, grants=lambda: B.meta["grants"], claims=cb)
            # A reads f -> claims it; B reading it afterwards does not make B a claimant
            ctx_a = tools.Ctx(A, "main", work, grants=lambda: A.meta["grants"], claims=ca)
            self.assertFalse(tools.run(ctx_a, "read", {"path": "f.py"})[1])
            self.assertFalse(tools.run(ctx_b, "read", {"path": "f.py"})[1])
            self.assertEqual(A.meta["claims"], [str(f)])
            self.assertNotIn(str(f), B.meta.get("claims", []))
            # commands of B cannot write A's file (read-only in B's sandbox), and are told why
            text, err = tools.run(ctx_b, "bash", {"command": "echo y >> f.py"})
            self.assertTrue(err)
            self.assertIn("claimed by other", text)
            self.assertEqual(f.read_text(), "x = 1\n")
            # deny: the edit does not happen
            deciders["pa"].decision = "deny"
            text, err = tools.run(ctx_b, "edit", {"path": "f.py", "old": "x = 1", "new": "x = 2", "reason": "rename x"})
            self.assertTrue(err)
            self.assertIn('claimed by "alpha", which denied', text)
            self.assertIn("rename x", deciders["pa"].asked[-1])            # A saw B's reason
            self.assertEqual(f.read_text(), "x = 1\n")
            # an unclear answer counts as no
            deciders["pa"].decision = None
            self.assertTrue(tools.run(ctx_b, "edit", {"path": "f.py", "old": "x = 1", "new": "x = 2"})[1])
            # share: B edits, now both claim it
            deciders["pa"].decision = "share"
            self.assertFalse(tools.run(ctx_b, "edit", {"path": "f.py", "old": "x = 1", "new": "x = 2"})[1])
            self.assertEqual(f.read_text(), "x = 2\n")
            self.assertIn(str(f), A.meta["claims"])
            self.assertIn(str(f), B.meta["claims"])
            # a third agent now has to ask both
            C = self.agent.start(None, "pc", None, None, "gamma")
            self.agent.set_grants(C.id, [{"path": str(work), "mode": "rw"}])
            cc = self.agent.Claims(self.agent.runners[C.id], "main")
            deciders["pa"].decision, deciders["pb"].decision = "share", "release"
            ok, msg = cc.permit(str(f), "tidy up")
            self.assertTrue(ok, msg)
            self.assertEqual(len(deciders["pb"].asked), 1)
            self.assertIn(str(f), C.meta["claims"])
            self.assertNotIn(str(f), B.meta["claims"])                     # B released it
            # the conversation is on both sides' timelines
            self.assertTrue(any(e["kind"] == "claim" and e.get("phase") == "end" and e["data"]["granted"] for e in C.events))
            self.assertTrue(any(e["kind"] == "claim" and e["data"].get("from") == C.id for e in A.events))
            # deleting an agent: its claims stop counting
            self.assertIn(str(f), cc.locked() + [x for x in A.meta["claims"]])
            self.assertTrue(self.agent.close(A.id))
            self.assertEqual(A.meta["claims"], [])
            # an idle agent from before a restart still counts, and asking wakes it
            self.agent.runners.pop(C.id)
            deciders["pc"].decision = "deny"
            self.assertFalse(cb.permit(str(f), "again")[0])
            self.assertIn(C.id, self.agent.runners)                        # woken to answer
        finally:
            providers.get = real_get
            for sid in list(self.agent.runners):
                self.agent.close(sid)

    def test_agents_sharing_a_host_take_turns(self):
        """Two agents whose models run on one machine (one slot): never two model calls at once, the waiting one
        shows it, and a claim question between them does not deadlock."""
        import json as _json
        from glance import providers, tools
        gate = providers.HostGate(1)
        live, peak = [0], [0]
        lock = threading.Lock()

        class OneGPU:
            model, host = "m", "box"

            def __init__(self, script):
                self.gate, self.script = gate, list(script)

            def chat(self, messages, tools_):
                with lock:
                    live[0] += 1
                    peak[0] = max(peak[0], live[0])
                time.sleep(0.3)
                with lock:
                    live[0] -= 1
                if not tools_:
                    return Reply(_json.dumps({"decision": "share", "reason": "fine"}))
                return self.script.pop(0) if self.script else Reply("done")
        work = self.root / "w"
        work.mkdir()
        (work / "f.py").write_text("a = 1\n")
        provs = {"pa": OneGPU([call("read", path=str(work / "f.py")), Reply("read it")]),
                 "pb": OneGPU([call("edit", path=str(work / "f.py"), old="a = 1", new="a = 2", reason="needs 2"), Reply("edited")])}
        real_get = providers.get
        providers.get = lambda name, model=None: provs[name]
        try:
            A = self.agent.start(None, "pa", None, None, "alpha")
            B = self.agent.start(None, "pb", None, None, "beta")
            for s in (A, B):
                self.agent.set_grants(s.id, [{"path": str(work), "mode": "rw"}])
            self.assertTrue(self.agent.runners[A.id].say("read f"))
            time.sleep(0.05)
            self.assertTrue(self.agent.runners[B.id].say("edit f"))
            for _ in range(300):
                if all(any(e["kind"] == "done" for e in s.events) for s in (A, B)):
                    break
                time.sleep(0.05)
            self.assertTrue(all(any(e["kind"] == "done" for e in s.events) for s in (A, B)), "an agent never finished (deadlock?)")
            self.assertEqual(peak[0], 1)                                    # one model call at a time on that machine
            waits = [e for s in (A, B) for e in s.events if e.get("icon") == "wait-host"]
            self.assertTrue(waits and "waiting for box" in waits[0]["detail"])
            self.assertEqual((work / "f.py").read_text(), "a = 2\n")      # B asked A (same machine) and got it
        finally:
            providers.get = real_get
            for sid in list(self.agent.runners):
                self.agent.close(sid)

    def test_host_gate_is_first_come_first_served_and_stoppable(self):
        from glance import providers
        gate = providers.HostGate(1)
        self.assertTrue(gate.acquire())
        order = []
        def take(name):
            gate.acquire()
            order.append(name)
            time.sleep(0.05)
            gate.release()
        threads = []
        for name in ("first", "second", "third"):
            th = threading.Thread(target=take, args=(name,))
            th.start()
            threads.append(th)
            time.sleep(0.05)
        stop = [False]
        waiter = threading.Thread(target=lambda: order.append(gate.acquire(stopped=lambda: stop[0])))
        waiter.start()
        time.sleep(0.1)
        stop[0] = True
        waiter.join(2)
        gate.release()
        [th.join(2) for th in threads]
        self.assertEqual(order[0], False)                                   # the stopped waiter gave up in line
        self.assertEqual(order[1:], ["first", "second", "third"])

    def test_compaction_keeps_working_within_context(self):
        """A model with a small context: older messages are summarised, the turn goes on, history stays valid."""
        big = self.root / "big.txt"
        big.write_text("line of text\n" * 300)          # ~3.9k characters per read
        asked = []

        class Small:
            model, context = "small", 3000              # tokens

            def __init__(self):
                self.n = 0

            def chat(self, messages, tools_):
                if not tools_ and messages[0]["content"].startswith("Below is the earlier part"):
                    asked.append(messages[0]["content"])
                    return Reply("SUMMARY: read big.txt several times; nothing changed yet.")
                self.n += 1
                if self.n <= 8:
                    return call("read", path="big.txt")
                return Reply("all done")
        s = self.events.create({"root": str(self.root)})
        s.emit("start")
        prov = Small()
        r = self.agent.Runner(s, prov, str(self.root))
        r.say("read it a lot")
        for _ in range(200):
            if s.events[-1]["kind"] == "done":
                break
            time.sleep(0.02)
        self.assertEqual(s.events[-1]["kind"], "done")
        self.assertEqual(s.events[-1]["exit"], 0)
        comp = [e for e in s.events if e["kind"] == "compact" and e.get("phase") == "end"]
        self.assertTrue(comp, "no compaction happened")
        self.assertLess(comp[0]["data"]["after"], comp[0]["data"]["before"])
        self.assertTrue(asked)
        msgs = r.main.messages
        self.assertLess(self.agent.tokens(msgs), 3000)
        self.assertTrue(any("SUMMARY: read big.txt" in str(m.get("content")) for m in msgs))
        # every tool result still follows the assistant message that called it
        for k, m in enumerate(msgs):
            if m["role"] == "tool":
                prev = next(x for x in reversed(msgs[:k]) if x["role"] != "tool")
                self.assertEqual(prev["role"], "assistant")
                self.assertIn(m["tool_call_id"], [c["id"] for c in prev["tool_calls"]])
        self.assertEqual(msgs[0]["role"], "system")
        self.assertNotEqual(msgs[1]["role"], "tool")

    def test_identity_tasks_and_review(self):
        """The user edits identity and tasks any time; the agent sees them, crosses tasks off; the user accepts or
        sends a task back with feedback, which wakes the agent."""
        from glance import providers
        seen = []

        class Worker:
            model = "w"

            def __init__(self):
                self.script = []

            def chat(self, messages, tools_):
                seen.append(str(messages[-1].get("content")))
                return self.script.pop(0) if self.script else Reply("ok")
        prov = Worker()
        real_get = providers.get
        providers.get = lambda name, model=None: prov
        try:
            s = self.agent.start(None, "w", None, None, "writer", identity="You write release notes.")
            self.agent.set_brief(s.id, tasks=[{"text": "draft notes"}, {"text": "fix typos"}])
            r = self.agent.runners[s.id]
            prov.script = [call("tasks", number=1, state="doing"), call("tasks", number=1, state="done"),
                           call("tasks", number=2, state="done"), Reply("drafted")]
            self.assertTrue(r.say("work on your tasks"))
            for _ in range(200):
                if any(e["kind"] == "done" for e in s.events):
                    break
                time.sleep(0.02)
            self.assertIn("You write release notes.", seen[0])
            self.assertIn("1. [todo] draft notes", seen[0])
            self.assertEqual(s.meta["tasks"][0]["state"], "review")            # crossed off = waiting for review
            # the agent cannot accept: only the user does
            self.assertTrue(any(e["kind"] == "tasks" and e["data"]["by"] == "agent" for e in s.events))
            # send it back with feedback: the idle agent is woken with the feedback
            prov.script = [Reply("redone"), call("tasks", number=1, state="done"), Reply("marked")]
            n_done = sum(1 for e in s.events if e["kind"] == "done")
            n_seen_before_redo = len(seen)
            self.agent.review(s.id, 1, False, "mention the new map")
            for _ in range(200):
                if sum(1 for e in s.events if e["kind"] == "done") > n_done:
                    break
                time.sleep(0.02)
            redo_turn = "\n".join(seen[n_seen_before_redo:])
            self.assertIn("Feedback from the user: mention the new map", redo_turn)
            self.assertIn("feedback: mention the new map", redo_turn)
            self.assertIn("These tasks are not finished", redo_turn)   # it stopped with an open task: sent on
            self.assertEqual(s.meta["tasks"][0]["state"], "review")
            # accept
            self.agent.review(s.id, 1, True)
            self.assertEqual(s.meta["tasks"][0]["state"], "accepted")
            # an edit while it works reaches it before its next step
            gate = threading.Event()
            class Slow(Worker):
                def chat(self, messages, tools_):
                    seen.append(str(messages[-1].get("content")))
                    if len(seen) == n_seen + 1:
                        gate.wait(5)
                        return call("glob", pattern="*")
                    return Reply("ok")
            n_seen = len(seen)
            r.chain = [Slow()]   # its models (r.provider is only the one that answered last)
            r.say("go on")
            time.sleep(0.1)
            self.agent.set_brief(s.id, identity="You write release notes. Keep them short.")
            gate.set()
            for _ in range(200):
                if len(seen) >= n_seen + 2:
                    break
                time.sleep(0.02)
            self.assertIn("The user changed your identity or tasks", seen[n_seen + 1])
            self.assertIn("Keep them short", seen[n_seen + 1])
            with self.assertRaises(ValueError):
                self.agent.review(s.id, 9, True)
        finally:
            providers.get = real_get
            for sid in list(self.agent.runners):
                self.agent.close(sid)

    def test_subtasks_and_changes_per_task(self):
        """Taking on a task: its plan becomes its subtasks; the overview lists the files changed for each task."""
        import json as _json
        import http.client
        from glance import providers, server
        from http.server import ThreadingHTTPServer
        from glance import agent as _agent
        f = self.root / "notes.txt"
        prov_script = [call("tasks", number=1, state="doing"),
                       call("plan", steps=[{"text": "write the notes", "state": "doing"}, {"text": "check them", "state": "todo"}]),
                       call("write", path=str(f), content="# notes\nhello\n"),
                       call("plan", steps=[{"text": "write the notes", "state": "done"}, {"text": "check them", "state": "done"}]),
                       call("tasks", number=1, state="done"), Reply("done")]
        seen = []

        class P:
            model = "p"

            def chat(self, messages, tools_):
                seen.append(str(messages[-1].get("content")))
                return prov_script.pop(0) if prov_script else Reply("ok")
        real_get = providers.get
        providers.get = lambda name, model=None: P()
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            s = _agent.start(None, "p", None, None, "notes")
            _agent.set_grants(s.id, [{"path": str(self.root), "mode": "rw"}])
            _agent.set_brief(s.id, tasks=[{"text": "write release notes"}])
            _agent.runners[s.id].say("work on your tasks")
            for _ in range(200):
                if any(e["kind"] == "done" for e in s.events):
                    break
                time.sleep(0.02)
            task = s.meta["tasks"][0]
            self.assertEqual(task["state"], "review")
            self.assertEqual([st["text"] for st in task["subtasks"]], ["write the notes", "check them"])
            self.assertEqual([st["state"] for st in task["subtasks"]], ["done", "done"])
            self.assertTrue(any("call plan with this task's subtasks" in x for x in seen))   # told to make subtasks
            c = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=10)
            c.request("GET", "/api/overview", headers={"Host": "127.0.0.1:%d" % httpd.server_address[1]})
            ov = {x["id"]: x for x in _json.loads(c.getresponse().read())}
            ch = ov[s.id]["task_changes"][0]
            self.assertEqual([x["path"] for x in ch], [str(f)])
            self.assertEqual((ch[0]["adds"], ch[0]["new"]), (2, True))
            self.assertIn("+hello", ch[0]["diff"])
        finally:
            httpd.shutdown()
            providers.get = real_get
            for sid in list(_agent.runners):
                _agent.close(sid)

    def test_delete_agent_from_before_a_restart(self):
        """An agent with no runner (the server restarted since) can still be deleted, and stops counting."""
        s = self.events.create({"title": "old", "provider": "x", "grants": [{"path": str(self.root), "mode": "rw"}],
                                "claims": [str(self.root / "f.py")]})
        self.assertNotIn(s.id, self.agent.runners)
        self.assertIn(s.id, [x.id for x in self.agent.agent_sessions()])
        self.assertTrue(self.agent.close(s.id))
        self.assertEqual((s.meta["grants"], s.meta["claims"], s.meta["closed"]), ([], [], True))
        self.assertNotIn(s.id, [x.id for x in self.agent.agent_sessions()])
        self.assertFalse(self.agent.close(s.id))   # already deleted

    def test_plan_without_doing_attaches_to_first_open_task(self):
        s = self.events.create({"title": "p", "tasks": [{"text": "a", "state": "accepted"}, {"text": "b", "state": "todo"}]})
        r = self.agent.Runner(s, Scripted([]), str(self.root))
        note = r.attach_plan([{"text": "step 1", "state": "doing"}])
        self.assertIn("task 2", note)
        self.assertEqual(s.meta["tasks"][1]["state"], "doing")
        self.assertEqual(s.meta["tasks"][1]["subtasks"], [{"text": "step 1", "state": "doing"}])
        self.assertNotIn("subtasks", s.meta["tasks"][0])

    def test_provider_error_ends_turn_visibly(self):
        from glance.providers import ProviderError

        class Broken:
            model = "x"

            def chat(self, m, t):
                raise ProviderError("HTTP 401 bad key")
        s = self.events.create({"root": str(self.root)})
        s.emit("start")
        r = self.agent.Runner(s, Broken(), str(self.root))
        r.say("hi")
        for _ in range(200):   # tried again a few times, then the user is asked
            if r.waiting_user:
                break
            time.sleep(0.02)
        self.assertIn("401", [e for e in s.events if e["kind"] == "ask"][0]["detail"])
        r.stop()
        for _ in range(100):
            if s.events[-1]["kind"] == "done":
                break
            time.sleep(0.02)
        self.assertTrue(any(e["kind"] == "error" and "401" in e["detail"] for e in s.events))
        self.assertEqual(s.events[-1]["exit"], 1)


if __name__ == "__main__":
    unittest.main()
