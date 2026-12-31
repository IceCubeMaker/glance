import http.client
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

from glance import agent, events, org, providers, tools
from glance.providers import Reply


def call(name, **args):
    call.n += 1
    return Reply(None, [{"id": "c%d" % call.n, "name": name, "args": args}])


call.n = 0


class Scripted:
    """Stands in for a model: returns the scripted replies in order and records what it was sent."""

    def __init__(self, replies):
        self.replies, self.seen = list(replies), []

    def chat(self, messages, tools):
        self.seen.append((list(messages), [t["name"] for t in tools]))
        return self.replies.pop(0) if self.replies else Reply("nothing left")


class OrgAgent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GLANCE_STATE"] = os.path.join(self.tmp.name, "state")
        prov_file = pathlib.Path(self.tmp.name, "providers.json")
        prov_file.write_text(
            json.dumps({"scripted": {"api": "openai", "models": ["m1"]}})
        )
        os.environ["GLANCE_PROVIDERS_FILE"] = str(prov_file)
        self.root = pathlib.Path(self.tmp.name, "proj")
        self.root.mkdir()
        self.agent, self.events, self.org = agent, events, org
        self.rounds = agent.rounds
        events._sessions.clear()
        agent.runners.clear()
        org.reset()
        self.dev = self.org.create_role(
            "dev",
            "developers",
            ("read", "write", "run", "web", "spawn", "ask_user", "assign"),
            group="code",
        )
        self.proj = self.org.create_project(
            "proj", "a project", str(self.root), [{"name": "t", "command": "true"}]
        )
        self.desk = self.org.create_desk(self.proj["id"], "desk", group="code")
        self.waits = (self.rounds.ANSWER_QUIET, self.rounds.RETRY_WAITS)
        self.rounds.ANSWER_QUIET, self.rounds.RETRY_WAITS = 0.1, (0.05, 0.05, 0.05)

    def tearDown(self):
        self.rounds.ANSWER_QUIET, self.rounds.RETRY_WAITS = self.waits
        os.environ.pop("GLANCE_PROVIDERS_FILE", None)
        for r in list(self.agent.runners.values()):
            r.stop()
        time.sleep(0.05)
        self.tmp.cleanup()

    def _session(self, title="agent"):
        s = self.events.create({"title": title, "root": str(self.root)})
        s.emit("start")
        return s

    def _org_agent(
        self,
        perms=("read", "write", "run", "web", "spawn", "ask_user", "assign"),
        title="agent",
    ):
        s = self._session(title)
        role = self.org.create_role(title + "-role", "", perms, group="code")
        seat = self.org.create_seat(self.desk["id"], role["id"])
        self.org.add_agent(s.id, roles=[role["id"]])
        self.org.sit(s.id, seat["id"])
        return s, role, seat

    def _runner(self, s, prov):
        r = self.agent.Runner(s, prov, str(self.root))
        self.agent.runners[s.id] = r
        return r

    def _wait_seen(self, prov, n, timeout=8):
        deadline = time.time() + timeout
        while len(prov.seen) < n and time.time() < deadline:
            time.sleep(0.02)

    def _wait_done(self, s, timeout=8):
        deadline = time.time() + timeout
        while (
            not (s.events and s.events[-1]["kind"] == "done") and time.time() < deadline
        ):
            time.sleep(0.02)

    # --- tool spec filtering by permissions ---

    def test_hidden_by_permissions_no_run(self):
        """A seated agent whose role lacks run must not see bash (or write/edit/create_task) in the specs."""
        s, role, seat = self._org_agent(perms=("read",))
        prov = Scripted([Reply("hi")])
        r = self._runner(s, prov)
        r.say("hello")
        self._wait_seen(prov, 1)
        names = prov.seen[0][1]
        self.assertNotIn("bash", names)
        self.assertNotIn("write", names)
        self.assertNotIn("edit", names)
        self.assertNotIn("create_task", names)
        self.assertNotIn("fetch", names)
        self.assertIn("my_seat", names)
        self.assertIn("read", names)
        r.stop()

    def test_org_tools_hidden_for_non_org(self):
        """A non-org agent gets none of the org tools."""
        s = self._session()
        prov = Scripted([Reply("hi")])
        r = self._runner(s, prov)
        r.say("hello")
        self._wait_seen(prov, 1)
        names = prov.seen[0][1]
        for tool in self.agent.ORG_TOOLS:
            self.assertNotIn(tool, names)
        self.assertIn("bash", names)
        r.stop()

    # --- accept / finish ---

    def test_accept_finish_true_done(self):
        s, role, seat = self._org_agent()
        task = self.org.create_task(
            self.proj["id"], role["id"], "the task", "", by=s.id
        )
        prov = Scripted(
            [
                call("accept_task", task=task["id"]),
                call("finish_task", task=task["id"], result="all good"),
                Reply("finished it"),
            ]
        )
        r = self._runner(s, prov)
        r.say("start")
        self._wait_done(s)
        r.stop()
        state = self.org.snapshot()["tasks"][task["id"]]["state"]
        self.assertEqual(state, "done")

    def test_accept_finish_false_stays_accepted(self):
        bad = self.org.create_project(
            "bad", "failing tests", str(self.root), [{"name": "t", "command": "false"}]
        )
        s, role, seat = self._org_agent()
        bad_desk = self.org.create_desk(bad["id"], "baddesk", group="code")
        bad_seat = self.org.create_seat(bad_desk["id"], role["id"])
        self.org.sit(s.id, bad_seat["id"])
        task = self.org.create_task(bad["id"], role["id"], "the task", "", by=s.id)
        prov = Scripted(
            [
                call("accept_task", task=task["id"]),
                call("finish_task", task=task["id"], result="x"),
                Reply("not done"),
            ]
        )
        r = self._runner(s, prov)
        r.say("start")
        self._wait_done(s)
        r.stop()
        state = self.org.snapshot()["tasks"][task["id"]]["state"]
        self.assertEqual(state, "accepted")
        tool_texts = [
            str(m.get("content", ""))
            for msgs, _ in prov.seen
            for m in msgs
            if m.get("role") == "tool"
        ]
        self.assertTrue(any("is not done" in t for t in tool_texts))

    # --- messaging ---

    def test_message_different_desks_refused(self):
        s1, role1, seat1 = self._org_agent(title="alice")
        desk2 = self.org.create_desk(self.proj["id"], "desk2", group="code")
        role2 = self.org.create_role(
            "bob-role",
            "",
            ("read", "write", "run", "web", "spawn", "ask_user", "assign"), group="code",
        )
        seat2 = self.org.create_seat(desk2["id"], role2["id"])
        s2 = self._session("bob")
        self.org.add_agent(s2.id, roles=[role2["id"]])
        self.org.sit(s2.id, seat2["id"])
        prov = Scripted([call("message", text="hi", to="bob"), Reply("ok")])
        r = self._runner(s1, prov)
        r.say("x")
        self._wait_seen(prov, 1)
        r.stop()
        tool_texts = [
            str(m.get("content", ""))
            for msgs, _ in prov.seen
            for m in msgs
            if m.get("role") == "tool"
        ]
        self.assertTrue(any("no such desk mate" in t for t in tool_texts))

    def test_message_same_desk_reaches_next_call(self):
        s1, role1, seat1 = self._org_agent(title="alice")
        seat3 = self.org.create_seat(self.desk["id"], role1["id"])
        s3 = self._session("carol")
        self.org.add_agent(s3.id, roles=[role1["id"]])
        self.org.sit(s3.id, seat3["id"])
        p1 = Scripted([call("message", text="ping", to="carol"), Reply("ok")])
        r1 = self._runner(s1, p1)
        r1.say("x")
        self._wait_done(s1)
        r1.stop()
        p3 = Scripted([Reply("got it")])
        r3 = self._runner(s3, p3)
        r3.say("hello")
        self._wait_seen(p3, 1)
        r3.stop()
        last_user = p3.seen[0][0][-1]
        self.assertEqual(last_user["role"], "user")
        self.assertIn("Messages at your desk", last_user["content"])
        self.assertIn("alice", last_user["content"])
        self.assertIn("ping", last_user["content"])
        self.assertIn("(to you)", last_user["content"])

    # --- stint change wipes memory ---

    def test_stint_change_wipes_messages(self):
        s, role, seat = self._org_agent(title="sam")
        role2 = self.org.create_role(
            "sam2", "", ("read", "write", "run", "web", "spawn", "ask_user", "assign"), group="code")
        seat2 = self.org.create_seat(self.desk["id"], role2["id"])
        self.org.grant_role(s.id, role2["id"])
        prov = Scripted(
            [call("write", path="a.txt", content="x"), Reply("done"), Reply("hi")]
        )
        r = self._runner(s, prov)
        r.say("hello", free=True)
        deadline = time.time() + 8
        while len(prov.seen) < 2 and time.time() < deadline:
            time.sleep(0.02)
        self.org.sit(
            s.id, seat2["id"]
        )  # keep_memory False: stint bumps, memory cleared
        r.say("again", free=True)
        deadline = time.time() + 8
        while len(prov.seen) < 3 and time.time() < deadline:
            time.sleep(0.02)
        r.stop()
        msgs = prov.seen[2][0]
        self.assertEqual(len(msgs), 2)
        self.assertEqual(msgs[0]["role"], "system")
        content = msgs[-1]["content"]
        self.assertIn(
            "[glance] You moved to another seat; what you were doing before is forgotten.",
            content,
        )
        self.assertIn("again", content)
        self.assertNotIn("a.txt", content)
        self.assertNotIn("wrote it", content)

    # --- apply_seat grants ---

    def test_apply_seat_sets_grants_ro_rw_none(self):
        s = self._session("alice")
        rw_role = self.org.create_role("rw", "", ("read", "write"), group="code")
        ro_role = self.org.create_role("ro", "", ("read",), group="code")
        plan_role = self.org.create_role("planner", "", ("read", "assign"), group="planning")
        rw_seat = self.org.create_seat(self.desk["id"], rw_role["id"])
        ro_seat = self.org.create_seat(self.desk["id"], ro_role["id"])
        plan_desk = self.org.create_desk(self.proj["id"], "planning", group="planning")
        plan_seat = self.org.create_seat(plan_desk["id"], plan_role["id"])
        self.org.add_agent(s.id, roles=[rw_role["id"], ro_role["id"]])
        runner = self._runner(s, Scripted([]))
        def norm(gs):
            return sorted([(g["path"], g["mode"]) for g in gs])
        self.org.sit(s.id, rw_seat["id"])
        self.agent.apply_seat(s.id)
        self.assertEqual(norm(runner.session.meta["grants"]), norm(self.org.access_for(s.id)))
        self.assertTrue(any(g["mode"] == "rw" for g in runner.session.meta["grants"]))
        self.org.sit(s.id, ro_seat["id"])
        self.agent.apply_seat(s.id)
        # code group access is determined by group/layers (access_for), not role write perm
        self.assertEqual(norm(runner.session.meta["grants"]), norm(self.org.access_for(s.id)))
        # planning group gets no file grants at all
        s2 = self._session("planner")
        self.org.add_agent(s2.id, roles=[plan_role["id"]])
        runner2 = self._runner(s2, Scripted([]))
        self.org.sit(s2.id, plan_seat["id"])
        self.agent.apply_seat(s2.id)
        self.assertEqual(runner2.session.meta["grants"], [])
        self.org.stand(s.id)
        self.agent.apply_seat(s.id)
        self.assertEqual(runner.session.meta["grants"], [])
        runner.stop(); runner2.stop()

    # --- dispatch ---

    def test_dispatch_moves_idle_on_duty_agent(self):
        dev_role = self.org.create_role("dev", "", ("read",), group="code")
        ops_role = self.org.create_role("ops", "", ("run",), group="code")
        desk_ops = self.org.create_desk(self.proj["id"], "desk_ops", group="code")
        seat_dev = self.org.create_seat(self.desk["id"], dev_role["id"])
        seat_ops = self.org.create_seat(desk_ops["id"], ops_role["id"])
        self.org.create_task(self.proj["id"], ops_role["id"], "ops work", "")
        s = self._session("mover")
        self.org.add_agent(s.id, roles=[dev_role["id"], ops_role["id"]])
        self.org.sit(s.id, seat_dev["id"])
        self.org.set_duty(s.id, True)
        prov = Scripted([Reply("ok")])
        r = self._runner(s, prov)
        self.agent.dispatch()
        self._wait_seen(prov, 1)
        r.stop()
        self.assertEqual(self.org.seat_of(s.id)["id"], seat_ops["id"])
        content = "\n".join(str(m.get("content", "")) for m in prov.seen[0][0])
        self.assertIn("moved to seat", content)
        self.assertIn("ops", content)

    def test_stop_sets_duty_false(self):
        s, role, seat = self._org_agent()
        self.org.set_duty(s.id, True)
        self.assertIn(s.id, self.org.agents_on_duty())
        r = self._runner(s, Scripted([Reply("hi")]))
        r.stop()
        self.assertNotIn(s.id, self.org.agents_on_duty())

    # --- duplicate ---

    def test_duplicate_copies_identity_model_roles_not_tasks(self):
        s1, role, seat = self._org_agent(title="alice")
        s1.meta["identity"] = "I am alice"
        s1.meta["provider"] = "scripted"
        s1.meta["model"] = "m1"
        s1.meta["gates"] = ["true"]
        s1.meta["models"] = ["m1", "m2"]
        s1.save_meta()
        task = self.org.create_task(self.proj["id"], role["id"], "t", "", by=s1.id)
        self.org.accept_task(s1.id, task["id"])

        class _FakeProv:
            model = "m1"

        real_get = providers.get
        providers.get = lambda name, model=None: _FakeProv()
        try:
            res = self.agent.duplicate(s1.id)
        finally:
            providers.get = real_get
        self.assertIn("id", res)
        s2 = self.events.get(res["id"])
        self.assertIsNotNone(s2)
        self.assertEqual(s2.meta.get("identity"), "I am alice")
        self.assertEqual(s2.meta.get("model"), "m1")
        self.assertEqual(s2.meta.get("gates"), ["true"])
        self.assertEqual(s2.meta.get("models"), ["m1", "m2"])
        agents = self.org.snapshot()["agents"]
        oa = agents[s2.id]
        self.assertEqual(set(oa["roles"]), {role["id"]})
        self.assertFalse(oa.get("duty"))
        self.assertIsNone(oa.get("seat"))
        self.assertIsNone(oa.get("parent"))
        self.assertFalse(s2.meta.get("tasks"))
        self.assertEqual(len(self.org.tasks_of(s1.id)), 1)

    # --- spawn_subagent with template ---

    def test_spawn_subagent_template_identity(self):
        s, role, seat = self._org_agent(title="alice")
        s.meta["identity"] = "I am the wise mentor"
        s.meta["provider"] = "scripted"
        s.meta["model"] = "m1"
        s.save_meta()
        r = self._runner(s, Scripted([Reply("x")]))
        captured = {}

        class FakeProv:
            engine = "openai"

            def chat(self, messages, tools):
                captured["messages"] = list(messages)
                return Reply("sub report")

        real_get = providers.get
        providers.get = lambda name, model=None: FakeProv()
        try:
            ctx = tools.Ctx(s, "main", str(self.root), spawn=r.spawn)
            text, err = tools.run(
                ctx, "spawn_subagent", {"task": "review this", "template": s.id}
            )
        finally:
            providers.get = real_get
        r.stop()
        self.assertFalse(err)
        self.assertIn("m1", text)
        self.assertIn("alice", text)
        system = captured["messages"][0]["content"]
        self.assertIn("Your identity", system)
        self.assertIn("I am the wise mentor", system)


class OrgServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["GLANCE_STATE"] = cls.tmp.name
        prov_file = pathlib.Path(cls.tmp.name, "providers.json")
        prov_file.write_text(
            json.dumps({"scripted": {"api": "openai", "models": ["m1"]}})
        )
        os.environ["GLANCE_PROVIDERS_FILE"] = str(prov_file)
        from glance import server

        events._sessions.clear()
        agent.runners.clear()
        org.reset()
        cls.events, cls.org, cls.agent = events, org, agent
        cls.server_mod = server
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.tmp.cleanup()

    def req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = {"X-Glance": "1", "Content-Type": "application/json"}
        data = json.dumps(body).encode() if body is not None else None
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.status, r.read()
        c.close()
        return out

    def _mk_session(self):
        s = self.events.create({"title": "t", "root": self.tmp.name})
        s.emit("start")
        return s

    def test_get_org_shape(self):
        s = self._mk_session()
        self.agent.runners[s.id] = self.agent.Runner(
            s, Scripted([]), str(self.tmp.name)
        )
        status, body = self.req("GET", "/api/org")
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertIn("org", d)
        self.assertIn("agents", d)
        self.assertIn("permissions", d)
        self.assertEqual(d["permissions"], self.org.PERMISSION_TEXT)
        self.assertIn(s.id, d["agents"])
        self.assertEqual(d["agents"][s.id]["title"], "t")
        self.assertIn("provider", d["agents"][s.id])
        self.assertIn("model", d["agents"][s.id])
        self.assertIn("colour", d["agents"][s.id])
        self.assertIn("busy", d["agents"][s.id])

    def test_post_org_ops_ok_and_error(self):
        s = self._mk_session()
        status, body = self.req(
            "POST",
            "/api/org",
            {
                "op": "create_role",
                "args": {
                    "name": "dev",
                    "description": "",
                    "permissions": ["read", "write"],
                    "group": "code",
                },
            },
        )
        self.assertEqual(status, 200)
        d = json.loads(body)
        self.assertTrue(d["ok"])
        self.assertIn("org", d)
        # unknown role -> OrgError -> 400
        status, body = self.req(
            "POST", "/api/org", {"op": "delete_role", "args": {"role_id": "nope-role"}}
        )
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))
        # add_agent with a bogus id -> 400
        status, body = self.req(
            "POST",
            "/api/org",
            {"op": "add_agent", "args": {"agent_id": "bogus-id", "roles": []}},
        )
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))


if __name__ == "__main__":
    unittest.main()
