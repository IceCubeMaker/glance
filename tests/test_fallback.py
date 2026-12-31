"""An agent's models in priority order: when one fails for any reason, the next one answers."""
import os
import pathlib
import tempfile
import time
import unittest

from glance import providers
from glance.providers import ProviderError, Reply


class Fake:
    """A model that answers or fails as told, and counts its calls."""
    context = 64000

    def __init__(self, name, fail=None, engine=None):
        self.name, self.model, self.fail, self.calls = name, name + "-m", fail, 0
        if engine:
            self.engine = engine

    def chat(self, messages, tools):
        self.calls += 1
        if self.fail:
            raise self.fail
        return Reply("answer from " + self.name)


class Chains(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GLANCE_STATE"] = os.path.join(self.tmp.name, "state")
        self.root = pathlib.Path(self.tmp.name, "proj")
        self.root.mkdir()
        from glance import agent, events
        events._sessions.clear()
        agent.runners.clear()
        self.agent, self.events = agent, events
        self.fakes = {}
        self.real_get = providers.get
        providers.get = self.get

    def get(self, name, model=None):
        if name not in self.fakes:
            raise ProviderError("unknown provider %r" % name)   # as the real one does
        return self.fakes[name]

    def tearDown(self):
        providers.get = self.real_get
        for r in list(self.agent.runners.values()):
            r.stop()
        time.sleep(0.05)
        self.tmp.cleanup()

    def runner(self, *fakes):
        for f in fakes:
            self.fakes[f.name] = f
        s = self.agent.start(None, None, None, None, "t", models=[{"provider": f.name} for f in fakes])
        return s, self.agent.runners[s.id]

    def notes(self, s):
        return [e["detail"] for e in s.events if e["kind"] == "error"]

    def test_a_failing_model_hands_the_call_to_the_next(self):
        a, b = Fake("a", ProviderError("a: HTTP 400 bad request")), Fake("b")
        s, r = self.runner(a, b)
        self.assertEqual(r.chat_on_host([{"role": "user", "content": "hi"}], []).text, "answer from b")
        self.assertIs(r.provider, b)
        self.assertTrue(any("a/a-m failed" in n and "using b/b-m" in n for n in self.notes(s)))

    def test_any_exception_counts_as_a_failure(self):
        s, r = self.runner(Fake("a", ConnectionResetError("reset")), Fake("b", ValueError("bad json")), Fake("c"))
        self.assertEqual(r.chat_on_host([], []).text, "answer from c")
        self.assertEqual(len(self.notes(s)), 2)

    def test_a_failed_model_is_passed_over_then_tried_first_again(self):
        a, b = Fake("a", ProviderError("a: HTTP 503", retry=True)), Fake("b")
        s, r = self.runner(a, b)
        r.chat_on_host([], [])
        r.chat_on_host([], [])
        self.assertEqual((a.calls, b.calls), (1, 2))   # second call went straight to b
        a.fail = None
        r.cool["a/a-m"] = time.time() - 1              # its cool-off is over
        self.assertEqual(r.chat_on_host([], []).text, "answer from a")
        self.assertIs(r.provider, a)

    def test_the_server_asked_wait_is_the_cool_off(self):
        a = Fake("a", ProviderError("a: HTTP 429", retry=True, retry_after=600))
        s, r = self.runner(a, Fake("b"))
        r.chat_on_host([], [])
        self.assertAlmostEqual(r.cool["a/a-m"], time.time() + 600, delta=5)

    def test_all_failed_raises_the_last_error_and_keeps_its_retry_hint(self):
        s, r = self.runner(Fake("a", ProviderError("a down")), Fake("b", ProviderError("b: 429", retry=True)))
        with self.assertRaises(ProviderError) as cm:
            r.chat_on_host([], [])
        self.assertIn("b: 429", str(cm.exception))
        self.assertTrue(cm.exception.retry)

    def test_a_whole_turn_finishes_on_the_fallback(self):
        a, b = Fake("a", ProviderError("a: quota exceeded per day")), Fake("b")
        s, r = self.runner(a, b)
        self.assertTrue(r.say("say hi", free=True))
        for _ in range(200):
            if s.events[-1]["kind"] == "done":
                break
            time.sleep(0.02)
        self.assertEqual(s.events[-1]["kind"], "done")
        self.assertEqual(s.events[-1].get("exit"), 0)
        self.assertGreater(b.calls, 0)

    def test_models_are_kept_and_survive_a_restart(self):
        s, r = self.runner(Fake("a"), Fake("b"))
        self.assertEqual(s.meta["models"], [{"provider": "a", "model": "a-m"}, {"provider": "b", "model": "b-m"}])
        self.assertEqual((s.meta["provider"], s.meta["model"]), ("a", "a-m"))
        self.agent.runners.clear()                      # as after a server restart
        r2 = self.agent.runner_for(s.id)
        self.assertEqual([p.name for p in r2.chain], ["a", "b"])

    def test_agents_from_before_chains_have_their_one_model(self):
        self.assertEqual(providers.entries_of({"provider": "x", "model": "y"}), [{"provider": "x", "model": "y"}])

    def test_changing_models_on_the_fly(self):
        s, r = self.runner(Fake("a"), Fake("b"))
        self.fakes["c"] = Fake("c")
        self.agent.set_models(s.id, [{"provider": "c"}, {"provider": "a"}])
        self.assertEqual([p.name for p in r.chain], ["c", "a"])
        self.assertEqual(s.meta["provider"], "c")
        self.assertEqual(r.chat_on_host([], []).text, "answer from c")
        with self.assertRaises(ValueError):
            self.agent.set_models(s.id, [])
        with self.assertRaises(ValueError):
            self.agent.set_models(s.id, [{"provider": "nope"}])

    def test_adding_claude_code_switches_the_engine_when_idle(self):
        from glance import claudecode
        s, r = self.runner(Fake("a"))
        self.fakes["cc"] = Fake("cc", engine="claude-code")
        self.agent.set_models(s.id, [{"provider": "cc"}, {"provider": "a"}])
        self.assertIsInstance(self.agent.runners[s.id], claudecode.ClaudeCodeRunner)
        r = self.agent.runners[s.id]
        r.busy = True
        with self.assertRaises(ValueError):
            self.agent.set_models(s.id, [{"provider": "a"}])
        r.busy = False

    def test_a_failed_claude_code_round_goes_to_the_next_model(self):
        cc, b = Fake("cc", engine="claude-code"), Fake("b")
        s, r = self.runner(cc, b)
        seen = []

        def cc_round(text):
            seen.append(r.provider.name)
            return "claude ended with an error", ("wait", time.time() + 900)   # a usage limit
        r._cc_round = cc_round
        final, status = r._round("say hi")
        self.assertEqual((final, status), ("answer from b", "ok"))
        self.assertEqual(seen, ["cc"])
        self.assertTrue(any("cc/cc-m failed" in n and "using b/b-m" in n for n in self.notes(s)))
        # the next round skips the limited Claude Code until its limit is over
        r._round("again")
        self.assertEqual(seen, ["cc"])

    def test_claude_code_after_a_failing_loop_model(self):
        a, cc = Fake("a", ProviderError("a: HTTP 401")), Fake("cc", engine="claude-code")
        s, r = self.runner(a, cc)
        r._cc_round = lambda text: ("done by claude", "ok")
        self.assertEqual(r._round("go"), ("done by claude", "ok"))
        self.assertEqual(a.calls, 1)                    # no in-turn retries while another model can take over

    def test_the_fallback_under_claude_code_really_works_with_files(self):
        cc = Fake("cc", engine="claude-code")
        writer = Fake("w")
        replies = [Reply(None, [{"id": "c1", "name": "write", "args": {"path": "out.txt", "content": "hello"}}]),
                   Reply("wrote it")]
        writer.chat = lambda messages, tools: replies.pop(0) if replies else Reply("done")
        self.fakes.update(cc=cc, w=writer)
        s = self.agent.start(str(self.root), None, None, None, "t", models=[{"provider": "cc"}, {"provider": "w"}])
        r = self.agent.runners[s.id]
        r._cc_round = lambda text: ("claude ended with an error", "error")
        self.assertEqual(r._round("write hello to out.txt"), ("wrote it", "ok"))
        self.assertEqual((self.root / "out.txt").read_text(), "hello")
        self.assertTrue(any(e["kind"] == "write" for e in s.events))

    def test_the_model_taking_over_from_another_engine_is_told(self):
        cc, b = Fake("cc", engine="claude-code"), Fake("b")
        seen = []
        b.chat = lambda messages, tools: (seen.append(messages[-1]["content"]), Reply("ok"))[1]
        s, r = self.runner(cc, b)
        r._cc_round = lambda text: ("limit", ("wait", None))
        r._round("go on")
        self.assertIn("Another model (cc/cc-m) worked on this", seen[0])
        self.assertTrue(seen[0].endswith("go on") or "go on" in seen[0])
        told = []
        r.cool.clear()
        r._cc_round = lambda text: (told.append(text), ("done", "ok"))[1]
        r._round("next")                                # back on Claude Code: told about b's work
        self.assertIn("Another model (b/b-m) worked on this", told[0])
        r._round("again")                               # same engine again: nothing to tell
        self.assertEqual(told[1], "again")

    def test_only_claude_code_models_change_the_model_of_the_process(self):
        c1, c2 = Fake("c1", engine="claude-code"), Fake("c2", engine="claude-code")
        s, r = self.runner(c1, c2)
        models = []

        def cc_round(text):
            models.append(r.provider.model)
            return ("limit", ("wait", None)) if r.provider is c1 else ("ok from c2", "ok")
        r._cc_round = cc_round
        self.assertEqual(r._round("go"), ("ok from c2", "ok"))
        self.assertEqual(models, ["c1-m", "c2-m"])


if __name__ == "__main__":
    unittest.main()
