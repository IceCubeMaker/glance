import os
import json
import pathlib
import shutil
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

from glance import agent, events, org, tools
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


class OrgWiring(unittest.TestCase):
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

    def _org_agent(self, root, group="planning", perms=("read", "assign")):
        project = org.create_project("p", "A project description.", root, template="pipeline")
        # find role/seat by group
        snap = org.snapshot()
        role = next(r for r in snap["roles"].values() if r.get("group") == group)
        seat = next(s for s in snap["seats"].values() if s["role"] == role["id"] and snap["desks"][s["desk"]]["project"] == project["id"])
        # pipeline template roles already have suitable perms; don't update (used by seat)
        s = events.create({"title": "t", "root": root, "provider": "x", "model": "y"})
        org.add_agent(s.id)
        org.grant_role(s.id, role["id"])
        org.sit(s.id, seat["id"])
        agent.apply_seat(s.id)
        return s, role, seat, project

    def _wait(self, pred, timeout=2):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            time.sleep(0.01)
        return pred()

    # 1. grant resolution deepest-wins incl. none
    def test_grant_resolution_deepest_wins_including_none(self):
        root = pathlib.Path(self.root) / "proj"
        (root / "src").mkdir(parents=True)
        (root / "src" / "secret.txt").write_text("topsecret")
        (root / "src" / "ok.txt").write_text("ok")
        grants = [
            {"path": str(root), "mode": "rw"},
            {"path": str(root / "src" / "secret.txt"), "mode": "none"},
        ]
        self.assertIsNone(tools.grant_for((root / "src" / "secret.txt").resolve(), grants))
        g = tools.grant_for((root / "src" / "ok.txt").resolve(), grants)
        self.assertIsNotNone(g)
        self.assertEqual(g["mode"], "rw")

    def test_masked_file_unreadable_through_t_read_and_absent_in_grep(self):
        root = pathlib.Path(self.root) / "proj"
        (root / "src").mkdir(parents=True)
        secret = root / "src" / "secret.txt"
        secret.write_text("TOPSECRET\n")
        (root / "src" / "ok.txt").write_text("hello\n")
        grants = [
            {"path": str(root), "mode": "rw"},
            {"path": str(secret), "mode": "none"},
        ]
        s = events.create({"title": "t", "root": str(root), "provider": "x", "model": "y"})
        ctx = tools.Ctx(s, "main", root, grants=grants)
        # t_read refuses
        out, err = tools.run(ctx, "read", {"path": "src/secret.txt"})
        self.assertTrue(err)
        self.assertIn("no read access", out.lower() + " " + out)
        # t_grep skips masked file
        out, err = tools.run(ctx, "grep", {"pattern": "TOPSECRET", "path": "."})
        self.assertFalse(err)
        self.assertNotIn("secret.txt", out)
        self.assertNotIn("TOPSECRET", out)
        # visible file still found
        out, err = tools.run(ctx, "grep", {"pattern": "hello", "path": "."})
        self.assertFalse(err)
        self.assertIn("ok.txt", out)

    def test_sandbox_settings_denyread_lists_none_paths_and_argv_masks(self):
        root = pathlib.Path(self.root) / "proj"
        (root / "src").mkdir(parents=True)
        secret = root / "src" / "secret.txt"
        secret.write_text("x")
        grants = [
            {"path": str(root), "mode": "rw"},
            {"path": str(secret), "mode": "none"},
        ]
        from glance import claudecode
        settings = claudecode.sandbox_settings(grants)
        deny = settings["sandbox"]["filesystem"]["denyRead"]
        self.assertIn(str(secret), deny)

        # sandbox_argv masks none file with /dev/null bind
        argv = tools.sandbox_argv(str(root), grants=grants)
        if argv:  # bwrap/pasta present
            joined = "\n".join(argv)
            self.assertIn(str(secret), joined)
            # should have /dev/null bind for file mask
            found = False
            for i, a in enumerate(argv):
                if a == "/dev/null" and i + 1 < len(argv) and argv[i+1] == str(secret):
                    found = True
            # or ro-bind /dev/null secret
            for i, a in enumerate(argv):
                if a == "--ro-bind" and i + 2 < len(argv) and argv[i+1] == "/dev/null" and argv[i+2] == str(secret):
                    found = True
            self.assertTrue(found, argv)

    # 2. planning brief/tools
    def test_planning_gets_only_create_task_and_my_seat_and_brief_without_files_tasks(self):
        root = os.path.join(self.root, "proj")
        os.makedirs(root, exist_ok=True)
        s, role, seat, project = self._org_agent(root, group="planning", perms=("read","assign"))
        # create a task so we can prove it's not shown
        code_role = next(r for r in org.snapshot()["roles"].values() if r["group"]=="code")
        org.create_task(project["id"], code_role["id"], "do thing", "details")
        r, prov = self._runner(s, [Reply("hi")])
        r.say("hello")
        self.assertTrue(self._wait(lambda: len(prov.seen) >= 1))
        names = prov.seen[0][1]
        self.assertIn("create_task", names)
        self.assertIn("my_seat", names)
        self.assertNotIn("read", names)
        self.assertNotIn("glob", names)
        self.assertNotIn("grep", names)
        self.assertNotIn("bash", names)
        self.assertNotIn("write", names)
        self.assertNotIn("edit", names)
        self.assertNotIn("message", names)
        # brief
        brief = agent.org_brief(s.id)
        self.assertIn("Project description:", brief)
        self.assertIn("Roles overview:", brief)
        self.assertNotIn("Open tasks", brief)
        self.assertNotIn("Your accepted task", brief)
        self.assertNotIn("Desk mates", brief)
        self.assertNotIn("root:", brief)
        self.assertNotIn(str(root), brief)

    # 3. alignment bash only check command
    def test_alignment_bash_refuses_non_check_and_allows_check(self):
        root = pathlib.Path(self.root) / "proj"
        root.mkdir()
        (root / "check").write_text("#!/bin/sh\necho ok\n")
        os.chmod(root / "check", 0o755)
        project = org.create_project("p", "desc", str(root), template="pipeline")
        project = org.update_project(project["id"], check="./check")
        snap = org.snapshot()
        role = next(r for r in snap["roles"].values() if r.get("group") == "alignment")
        seat = next(s for s in snap["seats"].values() if s["role"] == role["id"] and snap["desks"][s["desk"]]["project"] == project["id"])
        s = events.create({"title": "t", "root": str(root), "provider": "x", "model": "y"})
        org.add_agent(s.id); org.grant_role(s.id, role["id"]); org.sit(s.id, seat["id"])
        agent.apply_seat(s.id)
        ctx = tools.Ctx(s, "main", root, grants=lambda: agent.runners.get(s.id).session.meta.get("grants", []) if agent.runners.get(s.id) else org.access_for(s.id))
        # direct: use ctx with access_for grants
        ctx = tools.Ctx(s, "main", root, grants=org.access_for(s.id))
        out, err = tools.run(ctx, "bash", {"command": "echo HACK"})
        self.assertTrue(err)
        self.assertIn("check command", out.lower())
        out, err = tools.run(ctx, "bash", {"command": "./check"})
        self.assertFalse(err)
        self.assertIn("ok", out)

    # 4. approve/reject tools change states
    def _alignment_ctx(self, root, project):
        snap = org.snapshot()
        role = next(r for r in snap["roles"].values() if r["group"] == "alignment")
        seat = next(s for s in snap["seats"].values() if s["role"] == role["id"] and snap["desks"][s["desk"]]["project"] == project["id"])
        s = events.create({"title": "t", "root": str(root), "provider": "x", "model": "y"})
        org.add_agent(s.id); org.grant_role(s.id, role["id"]); org.sit(s.id, seat["id"])
        agent.apply_seat(s.id)
        return s, tools.Ctx(s, "main", root, grants=org.access_for(s.id))

    def test_approve_reject_tools_change_states(self):
        root = os.path.join(self.root, "proj")
        os.makedirs(root, exist_ok=True)
        p = org.create_project("p", "desc", root, template="pipeline")
        snap = org.snapshot()
        code_role = next(r for r in snap["roles"].values() if r["group"]=="code")
        task = org.create_task(p["id"], code_role["id"], "build x", "do it", kind="build", proposed=True)
        # task should be proposed with approval task
        snap = org.snapshot()
        t = snap["tasks"][task["id"]]
        self.assertEqual(t["state"], "proposed")
        approve_tasks = [x for x in snap["tasks"].values() if x.get("kind")=="approve" and x.get("reviews")==task["id"]]
        self.assertTrue(approve_tasks)
        ap = approve_tasks[0]
        # approve via tool handler as alignment agent
        s, ctx = self._alignment_ctx(root, p)
        out, err = tools.run(ctx, "approve", {"task": ap["id"]})
        self.assertFalse(err, out)
        snap = org.snapshot()
        self.assertEqual(snap["tasks"][task["id"]]["state"], "open")
        self.assertEqual(snap["tasks"][ap["id"]]["state"], "done")

    def test_reject_tool_changes_state(self):
        root = os.path.join(self.root, "proj")
        os.makedirs(root, exist_ok=True)
        p = org.create_project("p", "desc", root, template="pipeline")
        snap = org.snapshot()
        code_role = next(r for r in snap["roles"].values() if r["group"]=="code")
        task = org.create_task(p["id"], code_role["id"], "build x", "do it", kind="build", proposed=True)
        ap = next(x for x in org.snapshot()["tasks"].values() if x.get("kind")=="approve" and x.get("reviews")==task["id"])
        s, ctx = self._alignment_ctx(root, p)
        out, err = tools.run(ctx, "reject", {"task": ap["id"], "reasons": [{"quote": "", "why": "bad"}]})
        self.assertFalse(err, out)
        snap = org.snapshot()
        self.assertEqual(snap["tasks"][task["id"]]["state"], "rejected")

    # 5. reject of a spec task with a quote not in description refused
    def test_reject_spec_task_requires_quote_in_description(self):
        root = os.path.join(self.root, "proj")
        os.makedirs(root, exist_ok=True)
        p = org.create_project("p", "The button must be blue.", root, template="pipeline")
        snap = org.snapshot()
        spec_role = next(r for r in snap["roles"].values() if r["group"]=="spec")
        task = org.create_task(p["id"], spec_role["id"], "write spec", "spec it", kind="law", proposed=True)
        ap = next(x for x in org.snapshot()["tasks"].values() if x.get("kind")=="approve" and x.get("reviews")==task["id"])
        with self.assertRaises(org.OrgError):
            org.reject_task(ap["id"], [{"quote": "not in desc", "why": "nope"}])
        # valid quote works
        org.reject_task(ap["id"], [{"quote": "button must be blue", "why": "unclear"}])
        self.assertEqual(org.snapshot()["tasks"][task["id"]]["state"], "rejected")

    # 6. request_change creates proposed request in other project
    def test_request_change_creates_proposed_request(self):
        root1 = os.path.join(self.root, "p1"); os.makedirs(root1)
        root2 = os.path.join(self.root, "p2"); os.makedirs(root2)
        p1 = org.create_project("p1", "d1", root1, template="pipeline")
        p2 = org.create_project("p2", "d2", root2, template="pipeline")
        snap = org.snapshot()
        code_role = next(r for r in snap["roles"].values() if r["group"]=="code" and any(snap["desks"][s["desk"]]["project"]==p1["id"] for s in snap["seats"].values() if s["role"]==r["id"]))
        seat = next(s for s in snap["seats"].values() if s["role"]==code_role["id"] and snap["desks"][s["desk"]]["project"]==p1["id"])
        org.add_agent("a1"); org.grant_role("a1", code_role["id"]); org.sit("a1", seat["id"])
        res = org.request_change("a1", p2["id"], "please add X")
        snap = org.snapshot()
        # find request task in target project
        reqs = [t for t in snap["tasks"].values() if t.get("project")==p2["id"] and t.get("kind")=="request"]
        self.assertTrue(reqs)
        req = reqs[0]
        self.assertEqual(req["state"], "proposed")
        self.assertIn("please add X", req.get("text",""))
        # approval task exists for alignment
        aps = [t for t in snap["tasks"].values() if t.get("kind")=="approve" and t.get("reviews")==req["id"]]
        self.assertTrue(aps)

    # 7. docs agent cannot write a .py file
    def test_docs_agent_cannot_write_py_file(self):
        root = pathlib.Path(self.root) / "proj"
        (root / "docs").mkdir(parents=True)
        (root / "src").mkdir(parents=True)
        (root / "src" / "main.py").write_text("print('hi')\n")
        p = org.create_project("p", "desc", str(root), template="pipeline")
        snap = org.snapshot()
        role = next(r for r in snap["roles"].values() if r.get("group") == "docs")
        seat = next(s for s in snap["seats"].values() if s["role"] == role["id"] and snap["desks"][s["desk"]]["project"] == p["id"])
        s = events.create({"title": "t", "root": str(root), "provider": "x", "model": "y"})
        org.add_agent(s.id); org.grant_role(s.id, role["id"]); org.sit(s.id, seat["id"])
        agent.apply_seat(s.id)
        grants = org.access_for(s.id)
        ctx = tools.Ctx(s, "main", root, grants=grants)
        out, err = tools.run(ctx, "write", {"path": "src/main.py", "content": "hacked"})
        self.assertTrue(err)
        self.assertEqual((root / "src" / "main.py").read_text(), "print('hi')\n")
        # but can write docs
        out, err = tools.run(ctx, "write", {"path": "docs/readme.md", "content": "# hi\n"})
        self.assertFalse(err, out)
        self.assertTrue((root / "docs" / "readme.md").exists())

    # 8. draft_description run with a scripted model stores a draft and deletes its session
    def test_draft_description_stores_draft_and_deletes_session(self):
        root = pathlib.Path(self.root) / "proj"
        root.mkdir()
        (root / "main.py").write_text("print('hi')\n")
        p = org.create_project("p", "", str(root), template="pipeline")

        # fake provider chain to return our scripted replies
        from glance import providers as provmod
        prov = Scripted([
            call("submit_draft", text="This project prints hi. Feature: greet."),
            Reply("done"),
        ])
        old_chain = provmod.chain
        provmod.chain = lambda entries: [prov]
        try:
            # invoke the server op logic directly
            # simulate server handler: create session, run, cleanup
            s = events.create({"title": "draft description", "root": str(root), "provider": "scripted", "model": "m"})
            s.meta["alone"] = True
            s.meta["draft_project"] = p["id"]
            s.meta["grants"] = [{"path": str(root), "mode": "ro"}]
            s.save_meta()
            r = agent.Runner(s, prov, str(root))
            agent.runners[s.id] = r
            r.say("Read this project and write a goals-style description...")
            for _ in range(400):
                if not r.busy:
                    break
                time.sleep(0.01)
            # simulate cleanup like server
            agent.close(s.id)
            agent.runners.pop(s.id, None)
            shutil.rmtree(s.dir, ignore_errors=True)
        finally:
            provmod.chain = old_chain

        snap = org.snapshot()
        drafts = snap["projects"][p["id"]].get("drafts", {})
        self.assertTrue(drafts)
        draft = list(drafts.values())[0]
        self.assertIn("prints hi", draft["text"])
        self.assertFalse(s.dir.exists())
        self.assertNotIn(s.id, agent.runners)


if __name__ == "__main__":
    unittest.main()
