import os
import pathlib
import tempfile
import time
import unittest

from glance import agent, events, org
from glance.providers import Reply


def call(name, **args):
    call.n += 1
    return Reply(None, [{"id": "c%d" % call.n, "name": name, "args": args}])

call.n = 0


class Scripted:
    def __init__(self, replies):
        self.replies, self.seen = list(replies), []

    def chat(self, messages, toolspecs):
        self.seen.append((list(messages), [t["name"] for t in toolspecs]))
        return self.replies.pop(0) if self.replies else Reply("nothing left")


class OrgBasePrompts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        os.environ["GLANCE_STATE"] = os.path.join(self.root, "state")
        org.reset()
        events.SESSIONS = pathlib.Path(os.environ["GLANCE_STATE"]) / "sessions"
        events.SESSIONS.mkdir(parents=True, exist_ok=True)
        agent.runners.clear()
        call.n = 0

    def tearDown(self):
        for r in list(agent.runners.values()):
            r.stop()
        agent.runners.clear()
        org.reset()
        self.tmp.cleanup()

    def _runner(self, session, replies):
        prov = Scripted(replies)
        r = agent.Runner(session, prov, session.meta["root"])
        agent.runners[session.id] = r
        return r, prov

    def _wait(self, pred, timeout=2):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            time.sleep(0.01)
        return pred()

    def _org_agent(self, root, group="planning", *, identity=None, role_description=None, tests=()):
        project = org.create_project("p", "A project description.", root, template="pipeline", tests=tests)
        snap = org.snapshot()
        role = next(r for r in snap["roles"].values() if r.get("group") == group)
        if role_description is not None:
            with org.LOCK:
                org.load()
                org._org["roles"][role["id"]]["description"] = role_description
                org.save()
        seat = next(s for s in snap["seats"].values() if s["role"] == role["id"] and snap["desks"][s["desk"]]["project"] == project["id"])
        s = events.create({"title": "t", "root": root, "provider": "x", "model": "y", "identity": identity})
        org.add_agent(s.id)
        org.grant_role(s.id, role["id"])
        org.sit(s.id, seat["id"])
        agent.apply_seat(s.id)
        return s, role, seat, project

    def test_empty_identity_and_role_description_no_empty_headings(self):
        root = os.path.join(self.root, "proj")
        os.makedirs(root, exist_ok=True)
        s, role, seat, project = self._org_agent(root, group="code", identity="", role_description="")
        brief = agent.org_brief(s.id)
        self.assertIn(agent.GROUP_PROMPTS["code"], brief)
        self.assertNotIn("Your identity:", brief)
        self.assertNotIn("Your role:", brief)

    def test_identity_and_role_description_appended_when_present(self):
        root = os.path.join(self.root, "proj")
        os.makedirs(root, exist_ok=True)
        s, role, seat, project = self._org_agent(root, group="code", identity="I am careful.", role_description="Builds the thing.")
        brief = agent.org_brief(s.id)
        self.assertIn(agent.GROUP_PROMPTS["code"], brief)
        self.assertIn("Your identity:\nI am careful.", brief)
        self.assertIn("Your role: Builds the thing.", brief)

    def test_each_group_brief_contains_base_prompt(self):
        for group in ("planning", "alignment", "spec", "code", "docs"):
            with self.subTest(group=group):
                root = os.path.join(self.root, "proj-" + group)
                os.makedirs(root, exist_ok=True)
                s, role, seat, project = self._org_agent(root, group=group, identity="", role_description="")
                brief = agent.org_brief(s.id)
                self.assertIn(agent.GROUP_PROMPTS[group], brief)

    def test_empty_identity_agent_accepts_and_finishes_task(self):
        old = os.environ.get("GLANCE_SANDBOX")
        os.environ["GLANCE_SANDBOX"] = "0"
        try:
            root = os.path.join(self.root, "proj")
            os.makedirs(root, exist_ok=True)
            # a passing check command so finish_task's gate can run in this env
            with open(os.path.join(root, "check"), "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            os.chmod(os.path.join(root, "check"), 0o755)
            s, role, seat, project = self._org_agent(root, group="code", identity="", role_description="", tests=[])
            # create an open task for the code role
            task = org.create_task(project["id"], role["id"], "Do it", "details", state="open")
            r, prov = self._runner(s, [call("accept_task", task=task["id"]), call("finish_task", task=task["id"], result="done"), Reply("all done")])
            r.say("start")
            self.assertTrue(self._wait(lambda: org.snapshot()["tasks"][task["id"]]["state"] == "done", timeout=5))
        finally:
            if old is None:
                os.environ.pop("GLANCE_SANDBOX", None)
            else:
                os.environ["GLANCE_SANDBOX"] = old
        names = [n for seen in prov.seen for n in seen[1]]
        self.assertIn("accept_task", names)
        self.assertIn("finish_task", names)
        self.assertEqual(org.snapshot()["tasks"][task["id"]]["state"], "done")
        # brief had no identity heading but had base prompt
        brief = agent.org_brief(s.id)
        self.assertIn(agent.GROUP_PROMPTS["code"], brief)
        self.assertNotIn("Your identity:", brief)


if __name__ == "__main__":
    unittest.main()
