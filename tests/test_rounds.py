"""Agents go on until their tasks are finished, queue what they need from the user, and survive limits and restarts."""
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest

from glance.providers import ProviderError, Reply


def call(name, **args):
    call.n += 1
    return Reply(None, [{"id": "c%d" % call.n, "name": name, "args": args}])


call.n = 0
DONE = {1: lambda: call("tasks", number=1, state="done"), 2: lambda: call("tasks", number=2, state="done")}


class Model:
    """Scripted replies (a reply, an exception to raise, or a function of the messages); then only "nothing left"."""
    model, context = "scripted", 64000

    def __init__(self, replies):
        self.replies, self.seen = list(replies), []

    def chat(self, messages, tools):
        self.seen.append((json.dumps(messages, default=str), [t["name"] for t in tools]))
        r = self.replies.pop(0) if self.replies else Reply("nothing left")
        if isinstance(r, Exception):
            raise r
        return r(messages) if callable(r) else r


class RoundsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = pathlib.Path(self.tmp.name)
        os.environ["GLANCE_STATE"] = str(t / "state")
        self.root, self.other = t / "proj", t / "other"
        self.root.mkdir()
        self.other.mkdir()
        from glance import agent, events, providers, rounds, server
        events._sessions.clear()
        agent.runners.clear()
        server._overview_cache.clear()
        self.agent, self.events, self.rounds, self.server, self.providers = agent, events, rounds, server, providers
        self.saved = {k: getattr(rounds, k) for k in ("ANSWER_QUIET", "RETRY_WAITS", "LIMIT_WAITS", "STUCK_WAITS", "ERROR_WAIT_ALONE")}
        rounds.ANSWER_QUIET, rounds.RETRY_WAITS, rounds.LIMIT_WAITS = 0.2, (0.05, 0.05, 0.05), (0.3, 0.3, 0.3)
        rounds.STUCK_WAITS, rounds.ERROR_WAIT_ALONE = (0, 0.05), 0.05
        self.real_get = providers.get
        self.model = None
        providers.get = lambda name, model=None: self.model

    def tearDown(self):
        for sid in list(self.agent.runners):
            self.agent.close(sid)
        time.sleep(0.05)
        for k, v in self.saved.items():
            setattr(self.rounds, k, v)
        self.providers.get = self.real_get
        self.tmp.cleanup()

    def start(self, replies, tasks=(), prompt="work on your tasks", alone=False):
        self.model = Model(replies)
        s = self.agent.start(None, "p", None, None, "tester")
        self.agent.set_grants(s.id, [{"path": str(self.root), "mode": "rw"}])
        self.agent.set_brief(s.id, tasks=[t if isinstance(t, dict) else {"text": t} for t in tasks], no_questions=alone)
        r = self.agent.runners[s.id]
        self.assertTrue(r.say(prompt))
        return s, r

    def until(self, ready, what="it"):
        end = time.time() + 10
        while time.time() < end:
            if ready():
                return
            time.sleep(0.02)
        self.fail("%s never happened" % what)

    def finish(self, s, n=1):
        self.until(lambda: sum(e["kind"] == "done" for e in s.events) >= n, "done")
        return [e for e in s.events if e["kind"] == "done"][-1]

    def reply(self, s, n, **payload):
        """The user's answer to request number n."""
        q = next(q for q in s.meta["requests"] if q["n"] == n)
        ev = next(e for e in s.events if e.get("id") == q["id"])
        return self.agent._answer_handler(s, ev, payload)

    def states(self, s):
        return [t["state"] for t in s.meta["tasks"]]

    # ---------- going on ----------
    def test_ending_a_message_with_open_tasks_goes_on(self):
        s, r = self.start([Reply("I will start later"), call("write", path="a.txt", content="x"), DONE[1](), Reply("one left"),
                           DONE[2](), Reply("all done")], ["first", "second"])
        end = self.finish(s)
        self.assertEqual((end["exit"], end["detail"]), (0, "all done"))
        self.assertEqual(self.states(s), ["review", "review"])
        self.assertEqual(sum(e["kind"] == "continue" for e in s.events), 2)
        self.assertNotIn("running", s.meta)
        self.assertFalse(r.busy)

    def test_a_message_without_tasks_becomes_one(self):
        s, _ = self.start([call("write", path="a.txt", content="x"), Reply("written"), DONE[1](), Reply("done")], prompt="write a.txt")
        self.assertEqual(self.finish(s)["exit"], 0)
        self.assertEqual([(t["text"], t["state"]) for t in s.meta["tasks"]], [("write a.txt", "review")])

    def test_a_free_run_makes_no_task_and_stops_when_answered(self):
        s, r = self.start([call("write", path="a.txt", content="x"), Reply("written a.txt")], prompt="x")
        first = self.finish(s)   # (start() sends its prompt as a task; this agent then runs one without)
        self.model.replies = [call("write", path="b.txt", content="y"), Reply("written b.txt")]
        n = len(s.meta["tasks"])
        self.assertTrue(r.say("write b.txt", free=True))
        end = self.finish(s, 2)
        self.assertEqual((end["exit"], end["detail"]), (0, "written b.txt"))
        self.assertEqual(len(s.meta["tasks"]), n)
        self.assertTrue((self.root / "b.txt").exists())
        self.assertIn("one-off request, not a task", self.model.seen[-2][0])
        self.assertFalse(any(e["kind"] == "continue" for e in s.events if e["seq"] > first["seq"]))   # not sent on

    def test_a_simple_question_does_not_end_in_a_question_back(self):
        s, _ = self.start([Reply("It is a parser."), Reply("Yes, that was all.")], prompt="what is this?")
        self.assertEqual(self.finish(s)["exit"], 0)
        self.assertFalse(any(e["kind"] == "ask" for e in s.events))

    def test_no_progress_asks_the_user(self):
        for choice, exit_, state in ((self.rounds.FINISHED, 0, "review"), (self.rounds.STOP, 1, "todo")):
            s, r = self.start([Reply("hm")] * 3, ["hard one"])
            self.until(lambda: r.waiting_user, "the question")
            self.assertEqual(len(self.model.seen), 3)
            ask = [e for e in s.events if e["kind"] == "ask"][0]
            self.assertIn("No progress for 3 rounds", ask["detail"])
            self.assertTrue(self.agent._answer_handler(s, ask, {"answer": choice}))
            self.assertEqual(self.finish(s)["exit"], exit_)
            self.assertEqual(self.states(s), [state])

    def test_no_progress_answer_in_own_words_reaches_the_agent(self):
        s, r = self.start([Reply("hm")] * 3 + [DONE[1](), Reply("done")], ["hard one"])
        self.until(lambda: r.waiting_user, "the question")
        self.agent._answer_handler(s, [e for e in s.events if e["kind"] == "ask"][0], {"answer": "try the other parser"})
        self.assertEqual(self.finish(s)["exit"], 0)
        self.assertIn("The user says: try the other parser", self.model.seen[3][0])

    def test_tasks_finished_by_the_user_end_the_wait(self):
        for replies in ([Reply("hm")] * 3, [call("bash", command="git push", reason="push the fix to the remote"), call("wait_for_user"), Reply("waiting")]):
            s, r = self.start(replies, ["one"])
            self.until(lambda: r.waiting_user, "waiting")
            self.agent.review(s.id, 1, True)
            self.assertEqual(self.finish(s)["exit"], 0)
            self.assertEqual(s.open_events(), [])

    def test_the_shown_status_is_right_at_once(self):
        s, r = self.start([Reply("hm")] * 3, ["one"])
        self.until(lambda: r.waiting_user, "waiting")
        r.stop()
        self.finish(s)
        self.agent.set_brief(s.id, title="x")
        self.assertNotEqual(self.server.overview()[0]["status"], "working")
        self.model.replies = [lambda m: (time.sleep(0.3), Reply("hm"))[1]]
        r.say("again")
        self.assertEqual(self.server.overview()[0]["status"], "working")

    def test_step_limit_only_ends_the_round(self):
        old = dict(self.agent.MAX_STEPS)
        self.agent.MAX_STEPS["main"] = 2
        try:
            s, _ = self.start([call("write", path="%d.txt" % i, content="x") for i in range(5)] + [DONE[1](), Reply("done")], ["many files"])
            self.assertEqual(self.finish(s)["exit"], 0)
            self.assertTrue((self.root / "4.txt").exists())
        finally:
            self.agent.MAX_STEPS.update(old)

    # ---------- limits, errors, Stop ----------
    def test_usage_limit_is_waited_out(self):
        s, _ = self.start([ProviderError("HTTP 429 free-models-per-day", retry=True, retry_after=0.3), DONE[1](), Reply("done")], ["one"])
        self.assertEqual(self.finish(s)["exit"], 0)
        wait = [e for e in s.events if e.get("icon") == "wait-host" and "usage limit" in (e.get("detail") or "")]
        self.assertEqual(len(wait), 1)
        self.assertGreater(wait[0]["data"]["until"], wait[0]["ts"])

    def test_errors_are_retried_then_asked_about(self):
        s, r = self.start([ProviderError("bad key")] * 4 + [DONE[1](), Reply("done")], ["one"])
        self.until(lambda: r.waiting_user, "the question")
        ask = [e for e in s.events if e["kind"] == "ask"][0]
        self.assertIn("bad key", ask["detail"])
        self.agent._answer_handler(s, ask, {"answer": self.rounds.RETRY})
        self.assertEqual(self.finish(s)["exit"], 0)

    def test_stop_works_while_waiting_for_anything(self):
        self.rounds.LIMIT_WAITS = (60,)
        cases = {"limit": ([ProviderError("per day", retry=True, retry_after=60)], lambda s, r: any(e.get("icon") == "wait-host" for e in s.events)),
                 "approval": ([call("bash", command="rm -rf x"), call("wait_for_user"), Reply("waiting")], lambda s, r: r.waiting_user),
                 "own question": ([Reply("hm")] * 3, lambda s, r: r.waiting_user)}
        for name, (replies, ready) in cases.items():
            s, r = self.start(replies, ["one"])
            self.until(lambda: ready(s, r), name)
            seen, t0 = len(self.model.seen), time.time()
            r.stop()
            end = self.finish(s)
            self.assertLess(time.time() - t0, 1.5, name)
            self.assertIn("stopped", end["detail"])
            time.sleep(0.2)
            self.assertEqual(len(self.model.seen), seen, name)            # no round after Stop
            self.assertEqual(s.open_events(), [], name)
            self.assertNotIn("running", s.meta)

    # ---------- the queue ----------
    def test_works_on_the_other_task_before_it_waits(self):
        (self.root / "build").mkdir()
        s, r = self.start([call("bash", command="rm -rf build"), call("write", path="b.txt", content="x"), DONE[2](), Reply("second done"),
                           call("wait_for_user"), Reply("waiting"),
                           call("bash", command="rm -rf build"), DONE[1](), Reply("all done")], ["delete build", "write b.txt"])
        self.until(lambda: r.waiting_user, "waiting")
        self.assertEqual(self.states(s), ["todo", "review"])                # the second is finished, nobody answered yet
        self.assertTrue((self.root / "build").exists())
        self.assertEqual(self.server.overview()[0]["status"], "waiting")
        self.assertTrue(self.reply(s, 1, decision="approve"))
        self.assertEqual(self.finish(s)["exit"], 0)
        self.assertFalse((self.root / "build").exists())
        self.assertEqual(self.states(s), ["review", "review"])

    def test_stopping_at_the_first_request_is_not_accepted(self):
        """It ends its message right after asking: it is sent back to the task that needs no answer before it may wait."""
        s, r = self.start([call("bash", command="git push", reason="push the fix to the remote"), Reply("I need your approval"),
                           call("write", path="b.txt", content="x"), DONE[2](), Reply("second done"), Reply("nothing left"),
                           DONE[1](), Reply("done")], ["push", "write b.txt"])
        self.until(lambda: r.waiting_user, "waiting")
        self.assertEqual(self.states(s), ["todo", "review"])
        self.assertIn("Do everything that is possible without the answers", self.model.seen[2][0])
        self.reply(s, 1, decision="deny")
        self.assertEqual(self.finish(s)["exit"], 0)

    def test_answers_arrive_together(self):
        self.rounds.ANSWER_QUIET = 5
        s, r = self.start([call("ask_user", question="Colour?"), call("ask_user", question="Size?"),
                           call("bash", command="git push", reason="push the fix to the remote"), call("wait_for_user"), Reply("waiting"), DONE[1](), Reply("done")], ["one"])
        self.until(lambda: r.waiting_user, "waiting")
        seen = len(self.model.seen)
        self.assertEqual([n["kind"] for n in self.server.overview()[0]["needs"]], ["ask", "ask", "gate"])
        self.reply(s, 1, answer="blue")
        self.reply(s, 2, answer="XL")
        time.sleep(0.7)
        self.assertEqual(len(self.model.seen), seen)                        # still waiting for the third
        self.reply(s, 3, decision="deny")
        self.finish(s)
        got = self.model.seen[seen][0]
        for text in ("answered: blue", "answered: XL", "denied"):
            self.assertIn(text, got)

    def test_answer_while_working_comes_with_the_next_step(self):
        s = [None]

        def later(messages):
            self.reply(s[0], 1, answer="blue")
            return call("read", path="nothing")
        s[0], r = self.start([call("ask_user", question="Colour?"), lambda m: (time.sleep(0.2), later(m))[1], DONE[1](), Reply("done")], ["one"])
        self.finish(s[0])
        self.assertIn("answered: blue", self.model.seen[2][0])

    def test_an_approval_is_for_one_run_of_the_same_command(self):
        (self.root / "build").mkdir()
        s, r = self.start([call("bash", command="rm -rf build"), call("wait_for_user"), Reply("waiting"),
                           call("bash", command="rm -rf build other"),      # not what was approved: a new request
                           call("bash", command="rm -rf build"),            # uses the approval
                           call("bash", command="rm -rf build"),            # again: a new request
                           call("wait_for_user"), Reply("waiting")], ["one"])
        self.until(lambda: r.waiting_user, "waiting")
        self.reply(s, 1, decision="approve")
        self.until(lambda: len(s.meta["requests"]) == 3 and r.waiting_user, "the new requests")
        self.assertEqual(sum(e["kind"] == "run" and e.get("phase") == "start" for e in s.events), 1)
        self.assertEqual([q["target"] for q in r.open_requests()], ["rm -rf build other", "rm -rf build"])

    def test_the_same_request_is_one_card_and_a_no_stays_a_no(self):
        s, r = self.start([call("bash", command="git push", reason="push the fix to the remote"), call("bash", command="git push", reason="push the fix to the remote"), call("wait_for_user"), Reply("waiting"),
                           call("bash", command="git push", reason="push the fix to the remote"), DONE[1](), Reply("done")], ["one"])
        self.until(lambda: r.waiting_user, "waiting")
        self.reply(s, 1, decision="deny")
        self.finish(s)
        self.assertEqual(sum(e["kind"] == "gate" and e.get("phase") == "start" for e in s.events), 1)

    def test_waiting_with_nothing_open_does_not_hang(self):
        s, _ = self.start([call("wait_for_user"), DONE[1](), Reply("done")], ["one"])
        self.assertEqual(self.finish(s)["exit"], 0)
        self.assertIn("nothing is waiting", self.model.seen[1][0])

    def test_requests_left_at_the_end_are_withdrawn(self):
        s, r = self.start([call("bash", command="git push", reason="push the fix to the remote"), DONE[1](), Reply("done without it")], ["one"])
        self.assertEqual(self.finish(s)["exit"], 0)
        gate = [e for e in s.events if e["kind"] == "gate"][-1]
        self.assertEqual((gate["phase"], gate["data"].get("withdrawn")), ("end", True))
        self.assertEqual(self.server.overview()[0]["needs"], [])

    # ---------- access ----------
    def test_access_as_the_user_chose_it(self):
        s, r = self.start([call("request_access", path=str(self.other), mode="rw", reason="the config is there"),
                           call("wait_for_user"), Reply("waiting"), call("write", path=str(self.other / "x"), content="x"),
                           DONE[1](), Reply("done")], ["one"])
        self.until(lambda: r.waiting_user, "waiting")
        need = self.server.overview()[0]["needs"][0]
        self.assertEqual((need["target"], need["detail"], need["data"]["mode"]), (str(self.other), "the config is there", "rw"))
        self.reply(s, 1, decision="approve", mode="ro")                     # asked for rw, got ro
        self.finish(s)
        self.assertEqual(sorted((g["path"], g["mode"]) for g in s.meta["grants"]), sorted([(str(self.root), "rw"), (str(self.other), "ro")]))
        self.assertFalse((self.other / "x").exists())

    def test_protected_folders_are_refused_without_asking(self):
        s, _ = self.start([call("request_access", path="~/.ssh", mode="ro", reason="x"), call("request_access", path=str(self.root), mode="ro", reason="x"),
                           DONE[1](), Reply("done")], ["one"])
        self.finish(s)
        self.assertFalse(any(e["kind"] == "gate" for e in s.events))
        self.assertIn("already have this access", self.model.seen[2][0])

    # ---------- a task's check decides when it is done ----------
    def test_a_task_with_a_check_is_done_only_when_it_passes(self):
        s, r = self.start([DONE[1](), call("write", path="done.txt", content="ok"), DONE[1](), Reply("done")],
                          [{"text": "make done.txt", "check": "test -f done.txt"}])
        end = self.finish(s)
        self.assertEqual(end["exit"], 0)
        self.assertIn("Task 1 is not done: its check failed", self.model.seen[1][0])   # the first try, before the file
        self.assertEqual(s.meta["tasks"][0]["state"], "review")
        self.assertEqual((s.meta["tasks"][0]["checked"]["ok"], s.meta["tasks"][0]["checked"]["check"]), (True, "test -f done.txt"))
        self.assertTrue(any(e.get("target") == "test -f done.txt" for e in s.events if e.get("phase") == "start"))   # shown as a command

    def test_checks_for_every_task_and_attack_the_premise(self):
        gate = lambda m: (self.agent.set_gates(next(iter(self.agent.runners)), ["test -f ok.txt", " "]), DONE[1]())[1]
        s, r = self.start([gate, DONE[1](), call("write", path="ok.txt", content="x"), DONE[1](), Reply("done")], ["one"])
        end = self.finish(s)
        self.assertEqual(end["exit"], 0)
        self.assertEqual(s.meta["gates"], ["test -f ok.txt"])   # (the empty line was dropped)
        self.assertIn("the check for every task failed", self.model.seen[1][0])
        self.assertNotIn("Attack the Premise: this is the", self.model.seen[1][0])
        self.assertIn("Attack the Premise: this is the", self.model.seen[2][0])   # the second failure of the same check
        self.assertTrue(s.meta["gate_results"]["test -f ok.txt"]["ok"])
        self.assertNotIn("check_fails", s.meta["tasks"][0])

    def test_a_redo_can_bring_the_check_that_proves_it(self):
        s, r = self.start([DONE[1](), Reply("done")], ["one"])
        self.finish(s)
        self.model.replies = [call("write", path="fixed.txt", content="x"), DONE[1](), Reply("fixed")]
        self.agent.review(s.id, 1, False, "it is not fixed", check="test -f fixed.txt")
        end = self.finish(s, 2)
        self.assertEqual(end["exit"], 0)
        self.assertEqual(s.meta["tasks"][0]["check"], "test -f fixed.txt")
        self.assertIn("The user's check for it", self.model.seen[-3][0])
        self.assertTrue(s.meta["tasks"][0]["checked"]["ok"])

    def test_a_task_with_a_minimum_work_time(self):
        """Crossing it off early is refused (with what else to look for); stopping early starts it again."""
        slow = lambda m: (time.sleep(0.15), call("write", path="more.txt", content="x"))[1]
        s, r = self.start([DONE[1]()] + [slow] * 4 + [Reply("I think I am finished")] + [slow] * 30,
                          [{"text": "polish it", "min_minutes": 1}])
        self.agent.watch_deadlines()
        self.until(lambda: any("cannot be done yet" in m[0] for m in self.model.seen), "the refusal")
        refusal = next(m[0] for m in self.model.seen if "cannot be done yet" in m[0])
        self.assertIn("Look for more to do within this task", refusal)
        self.until(lambda: s.meta["tasks"][0].get("worked", 0) > 0.3, "work time counted")
        # its message ended the turn early: it is sent on (rounds) or started again (watcher), never left idle
        self.until(lambda: any(e["kind"] == "continue" for e in s.events), "sent on")
        self.assertIn(s.meta["tasks"][0]["state"], ("todo", "doing"))   # not crossed off
        r.stop()
        self.finish(s)

    def test_taking_a_task_gives_its_playbook(self):
        self.assertEqual(self.agent.playbook("Fix the crash when saving")[0], "bug fix")
        self.assertEqual(self.agent.playbook("Find out why the build is slow")[0], "investigation")
        self.assertEqual(self.agent.playbook("Refactor the parser")[0], "refactor")
        self.assertEqual(self.agent.playbook("Add a dark mode")[0], "feature")
        s, r = self.start([call("tasks", number=1, state="doing"), DONE[1](), Reply("done")], ["Fix the login bug"])
        self.finish(s)
        self.assertIn("Playbook (bug fix)", self.model.seen[1][0])
        self.assertIn("Reproduce it", self.model.seen[1][0])

    def test_a_redo_asks_to_turn_the_correction_into_a_check(self):
        s, r = self.start([DONE[1](), Reply("done")], ["one"])
        self.finish(s)
        self.model.replies = [DONE[1](), Reply("fixed")]
        self.agent.review(s.id, 1, False, "the login breaks on empty passwords")
        self.finish(s, 2)
        self.assertIn("turn it into a check that fails now", self.model.seen[-2][0])

    # ---------- agents giving each other tasks ----------
    def test_an_agent_gives_another_a_task_only_when_allowed(self):
        s, r = self.start([call("wait_for_user"), Reply("waiting")], ["one"])
        self.until(lambda: r.waiting_user, "waiting")
        b = self.agent.start(None, "p", None, None, "builder")
        self.agent.set_grants(b.id, [{"path": str(self.other), "mode": "rw"}])
        from glance import tools
        with self.assertRaises(tools.ToolError):
            r.give_task("builder", "build it")             # not allowed yet
        self.assertEqual(self.agent.set_can_task(s.id, [b.id]), [b.id])
        self.assertIn("builder", r.brief_text())
        self.model.replies = [DONE[1](), Reply("built")]   # what the builder does with it
        text = r.give_task("Builder", "build it")          # names are matched without case
        self.assertIn("task 1 given to builder", text)
        self.assertEqual((b.meta["tasks"][0]["text"], b.meta["tasks"][0]["from"]), ("build it", s.id))
        self.assertTrue(any(e["kind"] == "give" and e["data"]["to"] == b.id for e in s.events))
        self.until(lambda: any(e["kind"] == "done" for e in b.events), "the builder's run")
        self.assertIn("gave you a task", self.model.seen[-2][0])
        for bad in ([s.id], ["nobody"], "x"):
            with self.assertRaises(ValueError):
                self.agent.set_can_task(s.id, bad)

    # ---------- time limit ----------
    def test_it_stops_when_its_time_is_up(self):
        slow = lambda m: (time.sleep(0.2), call("write", path="a.txt", content="x"))[1]
        s, r = self.start([slow] * 50, ["one"])
        self.assertIsNotNone(self.agent.set_deadline(s.id, 0.002))   # about 0.1 s from now
        self.assertIn("then you are stopped", r.brief_text())
        self.agent.watch_deadlines()
        end = self.finish(s)
        self.assertEqual((end["exit"], end["detail"]), (0, "time is up: stopped after the time it was given"))
        self.assertNotIn("deadline", s.meta)
        self.assertEqual(self.states(s), ["todo"])   # not finished: it was only stopped
        for bad in (-1, 2000, "5", True):
            with self.assertRaises(ValueError):
                self.agent.set_deadline(s.id, bad)

    def test_more_time_and_no_limit(self):
        s, r = self.start([call("wait_for_user"), Reply("waiting")], ["one"])
        d = self.agent.set_deadline(s.id, 10)
        self.assertAlmostEqual(self.agent.set_deadline(s.id, 15, add=True), d + 900, delta=1)
        self.assertIsNone(self.agent.set_deadline(s.id, 0))

    # ---------- which programs it may run ----------
    def test_programs_set_on_the_map_apply_to_the_next_command(self):
        forbid = lambda m: (self.agent.set_commands(next(iter(self.agent.runners)), "git", "deny"), call("bash", command="git status"))[1]
        s, r = self.start([forbid, DONE[1](), Reply("done without git")], ["one"])
        self.assertEqual(self.finish(s)["exit"], 0)
        self.assertIn("Not allowed", self.model.seen[1][0])
        self.assertEqual(s.meta["commands"], {"default": "allow", "programs": {"git": "deny"}})
        self.assertEqual(self.agent.set_commands(s.id, "git", "inherit", default="ask"), {"default": "ask", "programs": {}})
        with self.assertRaises(ValueError):
            self.agent.set_commands(s.id, "../bin/x", "allow")

    def test_ask_first_programs_become_requests(self):
        ask = lambda m: (self.agent.set_commands(next(iter(self.agent.runners)), default="ask"), call("bash", command="make"))[1]
        s, r = self.start([ask, call("wait_for_user"), Reply("waiting")], ["one"])
        self.until(lambda: r.waiting_user, "the request")
        q = s.meta["requests"][-1]
        self.assertEqual((q["kind"], q["target"]), ("gate", "make"))
        self.assertIn("asked before make", q["detail"])

    # ---------- working alone ----------
    def test_alone_never_waits_and_never_approves(self):
        (self.root / "build").mkdir()
        s, r = self.start([call("bash", command="rm -rf build"), call("ask_user", question="ok?"),
                           call("request_access", path=str(self.other), mode="ro", reason="x"), DONE[1](), Reply("done, assumed blue")],
                          ["one"], alone=True)
        self.assertEqual(self.finish(s)["exit"], 0)
        self.assertTrue((self.root / "build").exists())
        self.assertEqual([g["path"] for g in s.meta["grants"]], [str(self.root)])
        ends = [e["data"] for e in s.events if e["kind"] in ("gate", "ask") and e.get("phase") == "end"]
        self.assertEqual(ends, [{"decision": "deny", "auto": True}] * 3)
        for name in self.agent.NEEDS_USER:
            self.assertNotIn(name, self.model.seen[0][1])
        self.assertIn("work alone", self.model.seen[0][0])

    def test_alone_and_stuck_is_pushed_on_not_stopped(self):
        """Nobody to ask: no progress for a while gets a firmer push (and rests when it stays stuck), never an end."""
        s, _ = self.start([Reply("hm")] * 6 + [DONE[1](), Reply("done after all")], ["one"], alone=True)
        end = self.finish(s)
        self.assertEqual((end["exit"], end["detail"]), (0, "done after all"))
        self.assertEqual(self.states(s), ["review"])
        self.assertIn("No progress for several rounds", self.model.seen[3][0])
        self.assertEqual(sum("pushing it on" in (e.get("detail") or "") for e in s.events), 2)
        self.assertTrue(any(e["kind"] == "wait-model" and "stuck" in (e.get("detail") or "") for e in s.events))   # the 2nd time it rests

    def test_alone_keeps_trying_after_errors(self):
        s, _ = self.start([ProviderError("down")] * 5 + [DONE[1](), Reply("back")], ["one"], alone=True)
        end = self.finish(s)
        self.assertEqual((end["exit"], end["detail"]), (0, "back"))
        self.assertTrue(any("keeps failing" in (e.get("detail") or "") for e in s.events))

    def test_switching_to_alone_closes_open_requests(self):
        s, r = self.start([call("ask_user", question="Colour?"), call("wait_for_user"), Reply("waiting"), DONE[1](), Reply("done")], ["one"])
        self.until(lambda: r.waiting_user, "waiting")
        self.agent.set_brief(s.id, no_questions=True)
        self.assertEqual(self.finish(s)["exit"], 0)
        self.assertEqual(s.open_events(), [])

    def test_alone_voids_approvals_not_used_yet(self):
        (self.root / "build").mkdir()
        go = threading.Event()
        s, r = self.start([call("bash", command="rm -rf build"), lambda m: (go.wait(5), call("bash", command="rm -rf build"))[1],
                           DONE[1](), Reply("done")], ["one"])
        self.until(lambda: s.meta.get("requests"), "the request")
        self.reply(s, 1, decision="approve")
        self.agent.set_brief(s.id, no_questions=True)
        go.set()
        self.finish(s)
        self.assertTrue((self.root / "build").exists())

    def test_stop_during_an_access_answer_gives_no_access(self):
        s, r = self.start([call("request_access", path=str(self.other), mode="rw", reason="x"), call("wait_for_user"), Reply("waiting")], ["one"])
        self.until(lambda: r.waiting_user, "waiting")
        from glance import tools
        real = tools.check_grant
        tools.check_grant = lambda *a: (r.stop(), real(*a))[1]     # Stop lands while the folder is being checked
        try:
            self.assertFalse(self.reply(s, 1, decision="approve", mode="rw"))
        finally:
            tools.check_grant = real
        self.finish(s)
        self.assertEqual([g["path"] for g in s.meta["grants"]], [str(self.root)])

    # ---------- restart ----------
    def restart(self, replies):
        """A new glance process on the same state folder: the old threads are cut off without cleaning up."""
        old = dict(self.agent.runners)
        for r in old.values():      # a killed process writes nothing any more
            r.session.emit = lambda *a, **k: {}
            r.session.save_meta = lambda: None
            r.stopping = True
            r.wake.set()
        self.agent.runners.clear()
        self.events._sessions.clear()
        self.server._overview_cache.clear()
        self.model = Model(replies)
        self.agent.resume_all()

    def test_goes_on_after_a_restart(self):
        hold = threading.Event()
        s, _ = self.start([call("write", path="a.txt", content="x"), Reply("half way"), lambda m: (hold.wait(5), Reply("lost"))[1]], ["one"])
        self.until(lambda: len(self.model.seen) == 3, "the third call")
        self.restart([DONE[1](), Reply("done")])
        hold.set()
        s = self.events.get(s.id)
        self.assertEqual(self.finish(s)["exit"], 0)
        first = self.model.seen[0][0]
        for text in ("glance was restarted", "half way", "work on your tasks"):
            self.assertIn(text, first)
        self.assertEqual(s.open_events(), [])

    def test_open_requests_survive_a_restart(self):
        s, r = self.start([call("ask_user", question="Colour?"), call("wait_for_user"), Reply("waiting")], ["one"])
        self.until(lambda: r.waiting_user, "waiting")
        self.restart([DONE[1](), Reply("done")])
        s = self.events.get(s.id)
        time.sleep(0.5)
        self.assertEqual(self.model.seen, [])                               # it waits without asking the model anything
        self.assertEqual(len(self.server.overview()[0]["needs"]), 1)
        self.assertTrue(self.reply(s, 1, answer="blue"))
        self.assertEqual(self.finish(s)["exit"], 0)
        self.assertIn("answered: blue", self.model.seen[0][0])

    def test_restarting_over_and_over_gives_up(self):
        s, r = self.start([call("ask_user", question="Colour?"), call("wait_for_user"), Reply("waiting")], ["one"])
        self.until(lambda: r.waiting_user, "waiting")
        s.meta["running"]["resumes"] = self.rounds.MAX_RESUMES
        s.save_meta()
        self.restart([])
        s = self.events.get(s.id)
        self.assertEqual(s.events[-1]["kind"], "done")
        self.assertEqual(s.events[-1]["exit"], 1)
        self.assertEqual(s.open_events(), [])
        self.assertNotIn("running", s.meta)


if __name__ == "__main__":
    unittest.main()
