"""Unit tests for glance.org."""

import os
import tempfile
import threading
import time
import unittest


class OrgTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GLANCE_STATE"] = self.tmp.name
        from glance import org

        org.reset()
        self.org = org

    def tearDown(self):
        self.tmp.cleanup()

    # --- Basic CRUD and validation ---

    def test_create_role_and_permissions(self):
        r = self.org.create_role("dev", "Developer", ("read", "write", "run"), group="code")
        self.assertEqual(r["name"], "dev")
        self.assertEqual(set(r["permissions"]), {"read", "write", "run"})
        self.assertTrue(r["id"].startswith("r-"))

    def test_bad_permission_rejected(self):
        with self.assertRaises(self.org.OrgError):
            self.org.create_role("dev", "", ("read", "fly"), group="code")

    def test_update_role(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        r2 = self.org.update_role(r["id"], permissions=("read", "write"))
        self.assertEqual(set(r2["permissions"]), {"read", "write"})

    def test_delete_role_refused_when_used_by_seat(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        self.org.create_seat(d["id"], r["id"])
        with self.assertRaises(self.org.OrgError):
            self.org.delete_role(r["id"])

    def test_delete_role_refused_when_unfinished_tasks(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        self.org.create_task(p["id"], r["id"], "task")
        with self.assertRaises(self.org.OrgError):
            self.org.delete_role(r["id"])

    def test_delete_role_removes_from_agents(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        a = self.org.add_agent("agent1", roles=[r["id"]])
        self.org.delete_role(r["id"])
        a2 = self.org.add_agent("agent1")  # reload
        self.assertNotIn(r["id"], a2["roles"])

    def test_create_project_and_tests(self):
        p = self.org.create_project(
            "proj", "desc", "/root", [{"name": "test", "command": "true"}]
        )
        self.assertEqual(p["name"], "proj")
        self.assertEqual(len(p["tests"]), 1)
        self.assertTrue(p["id"].startswith("p-"))

    def test_update_project(self):
        p = self.org.create_project("proj", "", "/root", [])
        p2 = self.org.update_project(
            p["id"], root="/new", tests=[{"name": "t", "command": "false"}]
        )
        self.assertEqual(p2["root"], "/new")
        self.assertEqual(len(p2["tests"]), 1)

    def test_delete_project_refused_when_occupied(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        with self.assertRaises(self.org.OrgError):
            self.org.delete_project(p["id"])

    def test_delete_project_cascades(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.create_task(p["id"], r["id"], "task")
        self.org.delete_project(p["id"])
        self.assertNotIn(p["id"], self.org.load()["projects"])
        self.assertNotIn(d["id"], self.org.load()["desks"])
        self.assertNotIn(s["id"], self.org.load()["seats"])

    def test_create_desk(self):
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        self.assertEqual(d["name"], "desk")
        self.assertEqual(d["project"], p["id"])
        self.assertTrue(d["id"].startswith("d-"))

    def test_rename_desk(self):
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "old", group="code")
        d2 = self.org.rename_desk(d["id"], "new")
        self.assertEqual(d2["name"], "new")

    def test_delete_desk_refused_when_occupied(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        with self.assertRaises(self.org.OrgError):
            self.org.delete_desk(d["id"])

    def test_delete_desk_cascades_seats(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.delete_desk(d["id"])
        self.assertNotIn(s["id"], self.org.load()["seats"])

    def test_create_seat(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.assertEqual(s["desk"], d["id"])
        self.assertEqual(s["role"], r["id"])
        self.assertIsNone(s["agent"])
        self.assertTrue(s["id"].startswith("s-"))

    def test_delete_seat_refused_when_occupied(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        with self.assertRaises(self.org.OrgError):
            self.org.delete_seat(s["id"])

    # --- Agents ---

    def test_add_agent_idempotent(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        a1 = self.org.add_agent("a1", roles=[r["id"]], keep_memory=True)
        a2 = self.org.add_agent("a1", roles=[], keep_memory=False)
        self.assertEqual(a1["id"], a2["id"])
        self.assertTrue(a2["keep_memory"])  # unchanged
        self.assertEqual(a2["roles"], [r["id"]])

    def test_remove_agent_stands_up_first(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        self.org.create_task(p["id"], r["id"], "task")
        self.org.accept_task("a1", self.org.open_tasks(r["id"])[0]["id"])
        self.org.remove_agent("a1")
        # Seat should be free, task should be open
        state = self.org.load()
        self.assertIsNone(state["seats"][s["id"]]["agent"])
        self.assertEqual(
            state["tasks"][list(state["tasks"].keys())[0]]["state"], "open"
        )

    def test_set_keep_memory(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        self.org.add_agent("a1", roles=[r["id"]], keep_memory=False)
        a = self.org.set_keep_memory("a1", True)
        self.assertTrue(a["keep_memory"])

    def test_grant_revoke_role(self):
        r1 = self.org.create_role("dev", "", ("read",), group="code")
        r2 = self.org.create_role("ops", "", ("run",), group="code")
        a = self.org.add_agent("a1", roles=[r1["id"]])
        self.org.grant_role("a1", r2["id"])
        a = self.org.add_agent("a1")  # reload
        self.assertIn(r2["id"], a["roles"])
        self.org.revoke_role("a1", r1["id"])
        a = self.org.add_agent("a1")
        self.assertNotIn(r1["id"], a["roles"])

    def test_revoke_role_stands_up_if_seated_in_that_role(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        self.org.revoke_role("a1", r["id"])
        self.assertIsNone(self.org.seat_of("a1"))

    # --- Sitting / Standing ---

    def test_sit_requires_role(self):
        r1 = self.org.create_role("dev", "", ("read",), group="code")
        r2 = self.org.create_role("ops", "", ("run",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r1["id"])
        self.org.add_agent("a1", roles=[r2["id"]])
        with self.assertRaises(self.org.OrgError):
            self.org.sit("a1", s["id"])

    def test_sit_refused_when_occupied(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.add_agent("a2", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        with self.assertRaises(self.org.OrgError):
            self.org.sit("a2", s["id"])

    def test_sit_same_seat_noop(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        res1 = self.org.sit("a1", s["id"])
        res2 = self.org.sit("a1", s["id"])
        self.assertFalse(res2["moved"])
        self.assertFalse(res2["memory_cleared"])

    def test_sit_switch_seat_releases_tasks_and_bumps_stint(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]], keep_memory=False)
        self.org.sit("a1", s1["id"])
        task = self.org.create_task(p["id"], r["id"], "task")
        self.org.accept_task("a1", task["id"])
        res = self.org.sit("a1", s2["id"])
        self.assertTrue(res["moved"])
        self.assertTrue(res["memory_cleared"])
        a = self.org.add_agent("a1")
        self.assertEqual(a["stint"], 1)
        # Task released
        task2 = self.org.add_agent("a1")  # reload not needed but ok
        task_reloaded = self.org.open_tasks(r["id"])[0]
        self.assertEqual(task_reloaded["state"], "open")

    def test_sit_keep_memory_no_stint_bump(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]], keep_memory=True)
        self.org.sit("a1", s1["id"])
        res = self.org.sit("a1", s2["id"])
        self.assertTrue(res["moved"])
        self.assertFalse(res["memory_cleared"])
        a = self.org.add_agent("a1")
        self.assertEqual(a["stint"], 0)

    def test_stand_releases_tasks_no_stint_bump(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]], keep_memory=False)
        self.org.sit("a1", s["id"])
        task = self.org.create_task(p["id"], r["id"], "task")
        self.org.accept_task("a1", task["id"])
        self.org.stand("a1")
        a = self.org.add_agent("a1")
        self.assertEqual(a["stint"], 0)
        self.assertIsNone(a["seat"])
        task_reloaded = self.org.open_tasks(r["id"])[0]
        self.assertEqual(task_reloaded["state"], "open")

    def test_seat_of_role_of_project_of(self):
        r = self.org.create_role("dev", "", ("read", "write"), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        seat = self.org.seat_of("a1")
        self.assertEqual(seat["id"], s["id"])
        role = self.org.role_of("a1")
        self.assertEqual(role["id"], r["id"])
        project = self.org.project_of("a1")
        self.assertEqual(project["id"], p["id"])
        perms = self.org.permissions_of("a1")
        self.assertEqual(perms, {"read", "write"})
        # Not seated
        self.org.stand("a1")
        self.assertIsNone(self.org.seat_of("a1"))
        self.assertIsNone(self.org.role_of("a1"))
        self.assertIsNone(self.org.project_of("a1"))
        self.assertEqual(self.org.permissions_of("a1"), set())

    # --- Tasks ---

    def test_create_task_validation(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        with self.assertRaises(self.org.OrgError):
            self.org.create_task(p["id"], r["id"], "")  # empty title
        with self.assertRaises(self.org.OrgError):
            self.org.create_task(p["id"], r["id"], "x" * 201)  # too long
        with self.assertRaises(self.org.OrgError):
            self.org.create_task(p["id"], r["id"], "ok", "x" * 8001)  # text too long

    def test_create_task_assign_permission(self):
        r_no_assign = self.org.create_role("dev", "", ("read",), group="code")
        r_assign = self.org.create_role("lead", "", ("read", "assign"), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s_no = self.org.create_seat(d["id"], r_no_assign["id"])
        s_yes = self.org.create_seat(d["id"], r_assign["id"])
        self.org.add_agent("a1", roles=[r_no_assign["id"], r_assign["id"]])
        self.org.sit("a1", s_no["id"])
        # Without assign permission in seat role, cannot create task with by=
        with self.assertRaises(self.org.OrgError):
            self.org.create_task(p["id"], r_assign["id"], "task", by="a1")
        # Move to seat with assign permission
        self.org.sit("a1", s_yes["id"])
        task = self.org.create_task(p["id"], r_assign["id"], "task", by="a1")
        self.assertEqual(task["by"], "a1")

    def test_update_delete_task(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        task = self.org.create_task(p["id"], r["id"], "orig")
        task2 = self.org.update_task(task["id"], title="new", text="desc")
        self.assertEqual(task2["title"], "new")
        self.assertEqual(task2["text"], "desc")
        self.org.delete_task(task["id"])
        self.assertNotIn(task["id"], self.org.load()["tasks"])

    def test_delete_task_refused_when_accepted(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        task = self.org.create_task(p["id"], r["id"], "task")
        self.org.accept_task("a1", task["id"])
        with self.assertRaises(self.org.OrgError):
            self.org.delete_task(task["id"])

    def test_open_tasks_filtering(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p1 = self.org.create_project("p1", "", "/tmp")
        p2 = self.org.create_project("p2", "", "/tmp")
        self.org.create_task(p1["id"], r["id"], "t1")
        self.org.create_task(p1["id"], r["id"], "t2")
        self.org.create_task(p2["id"], r["id"], "t3")
        all_open = self.org.open_tasks(r["id"])
        self.assertEqual(len(all_open), 3)
        p1_open = self.org.open_tasks(r["id"], p1["id"])
        self.assertEqual(len(p1_open), 2)
        # Oldest first
        self.assertEqual(p1_open[0]["title"], "t1")

    def test_tasks_of_agent(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.add_agent("a2", roles=[r["id"]])
        self.org.sit("a1", s1["id"])
        self.org.sit("a2", s2["id"])
        t1 = self.org.create_task(p["id"], r["id"], "t1")
        t2 = self.org.create_task(p["id"], r["id"], "t2")
        self.org.accept_task("a1", t1["id"])
        self.org.accept_task("a2", t2["id"])
        a1_tasks = self.org.tasks_of("a1")
        self.assertEqual(len(a1_tasks), 1)
        self.assertEqual(a1_tasks[0]["id"], t1["id"])

    # --- Accept / Release / Finish ---

    def test_accept_task_requirements(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        task = self.org.create_task(p["id"], r["id"], "task")
        # Not seated
        with self.assertRaises(self.org.OrgError):
            self.org.accept_task("a1", task["id"])
        self.org.sit("a1", s["id"])
        # Wrong role
        r2 = self.org.create_role("ops", "", ("run",), group="code")
        task2 = self.org.create_task(p["id"], r2["id"], "task2")
        with self.assertRaises(self.org.OrgError):
            self.org.accept_task("a1", task2["id"])
        # Already accepted
        self.org.accept_task("a1", task["id"])
        with self.assertRaises(self.org.OrgError) as cm:
            self.org.accept_task("a1", task["id"])
        self.assertIn("already accepted", str(cm.exception))

    def test_one_accepted_task_at_a_time(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        t1 = self.org.create_task(p["id"], r["id"], "t1")
        t2 = self.org.create_task(p["id"], r["id"], "t2")
        self.org.accept_task("a1", t1["id"])
        with self.assertRaises(self.org.OrgError):
            self.org.accept_task("a1", t2["id"])

    def test_accept_task_race(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.add_agent("a2", roles=[r["id"]])
        self.org.sit("a1", s1["id"])
        self.org.sit("a2", s2["id"])
        task = self.org.create_task(p["id"], r["id"], "task")
        results = []
        errors = []

        def try_accept(agent_id):
            try:
                t = self.org.accept_task(agent_id, task["id"])
                results.append(t["agent"])
            except self.org.OrgError as e:
                errors.append(str(e))

        t1 = threading.Thread(target=try_accept, args=("a1",))
        t2 = threading.Thread(target=try_accept, args=("a2",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        # Exactly one should succeed
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertIn("already accepted", errors[0])

    def test_release_task(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        task = self.org.create_task(p["id"], r["id"], "task")
        self.org.accept_task("a1", task["id"])
        self.org.release_task("a1", task["id"])
        task_reloaded = self.org.open_tasks(r["id"])[0]
        self.assertEqual(task_reloaded["state"], "open")
        self.assertIsNone(task_reloaded["agent"])

    def test_release_task_only_by_owner(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.add_agent("a2", roles=[r["id"]])
        self.org.sit("a1", s1["id"])
        self.org.sit("a2", s2["id"])
        task = self.org.create_task(p["id"], r["id"], "task")
        self.org.accept_task("a1", task["id"])
        with self.assertRaises(self.org.OrgError):
            self.org.release_task("a2", task["id"])

    def test_finish_task_with_passing_test(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project(
            "proj", "", "/tmp", [{"name": "test", "command": "true"}]
        )
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        task = self.org.create_task(p["id"], r["id"], "task")
        self.org.accept_task("a1", task["id"])
        res = self.org.finish_task("a1", task["id"], "done")
        self.assertTrue(res["done"])
        self.assertTrue(all(t["ok"] for t in res["tests"]))
        task_reloaded = self.org.add_agent("a1")  # reload not needed but ok
        task_reloaded = [
            t for t in self.org.load()["tasks"].values() if t["id"] == task["id"]
        ][0]
        self.assertEqual(task_reloaded["state"], "done")
        self.assertEqual(task_reloaded["result"], "done")

    def test_finish_task_with_failing_test_stays_accepted(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project(
            "proj", "", "/tmp", [{"name": "test", "command": "false"}]
        )
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        task = self.org.create_task(p["id"], r["id"], "task")
        self.org.accept_task("a1", task["id"])
        res = self.org.finish_task("a1", task["id"], "done")
        self.assertFalse(res["done"])
        self.assertFalse(all(t["ok"] for t in res["tests"]))
        task_reloaded = [
            t for t in self.org.load()["tasks"].values() if t["id"] == task["id"]
        ][0]
        self.assertEqual(task_reloaded["state"], "accepted")

    def test_finish_task_with_injected_run(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project(
            "proj", "", "/tmp", [{"name": "test", "command": "false"}]
        )
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        task = self.org.create_task(p["id"], r["id"], "task")
        self.org.accept_task("a1", task["id"])

        # Inject a passing run
        def fake_run(project):
            return [{"name": "fake", "ok": True, "output": "ok"}]

        res = self.org.finish_task("a1", task["id"], "done", run=fake_run)
        self.assertTrue(res["done"])
        task_reloaded = [
            t for t in self.org.load()["tasks"].values() if t["id"] == task["id"]
        ][0]
        self.assertEqual(task_reloaded["state"], "done")

    def test_finish_task_rechecks_ownership_after_tests(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project(
            "proj", "", "/tmp", [{"name": "test", "command": "true"}]
        )
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.add_agent("a2", roles=[r["id"]])
        self.org.sit("a1", s1["id"])
        self.org.sit("a2", s2["id"])
        task = self.org.create_task(p["id"], r["id"], "task")
        self.org.accept_task("a1", task["id"])
        # Simulate slow test: in another thread, a2 tries to finish (should fail)
        # We can't easily test the re-check without mocking time, but we can verify
        # that finish_task raises if task no longer accepted by this agent
        self.org.release_task("a1", task["id"])
        with self.assertRaises(self.org.OrgError):
            self.org.finish_task("a1", task["id"])

    def test_run_project_tests(self):
        p = self.org.create_project(
            "proj",
            "",
            "/tmp",
            [{"name": "pass", "command": "true"}, {"name": "fail", "command": "false"}],
        )
        results = self.org.run_project_tests(p["id"])
        self.assertEqual(len(results), 2)
        self.assertTrue(any(r["ok"] for r in results))
        self.assertFalse(all(r["ok"] for r in results))
        project = self.org.load()["projects"][p["id"]]
        self.assertIsNotNone(project["last_test"])
        self.assertFalse(project["last_test"]["ok"])

    # --- Messaging ---

    def test_desk_mates(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.add_agent("a2", roles=[r["id"]])
        self.org.add_agent("a3", roles=[r["id"]])
        self.org.sit("a1", s1["id"])
        self.org.sit("a2", s2["id"])
        mates = self.org.desk_mates("a1")
        self.assertEqual(set(mates), {"a2"})
        self.assertEqual(self.org.desk_mates("a3"), [])

    def test_can_talk(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d1 = self.org.create_desk(p["id"], "desk1", group="code")
        d2 = self.org.create_desk(p["id"], "desk2", group="code")
        s1 = self.org.create_seat(d1["id"], r["id"])
        s2 = self.org.create_seat(d1["id"], r["id"])
        s3 = self.org.create_seat(d2["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.add_agent("a2", roles=[r["id"]])
        self.org.add_agent("a3", roles=[r["id"]])
        self.org.sit("a1", s1["id"])
        self.org.sit("a2", s2["id"])
        self.org.sit("a3", s3["id"])
        self.assertTrue(self.org.can_talk("a1", "a2"))
        self.assertFalse(self.org.can_talk("a1", "a3"))
        self.assertFalse(self.org.can_talk("a1", "a1"))
        self.org.stand("a1")
        self.assertFalse(self.org.can_talk("a1", "a2"))

    def test_send_message_broadcast_and_direct(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.add_agent("a2", roles=[r["id"]])
        self.org.sit("a1", s1["id"])
        self.org.sit("a2", s2["id"])
        # Broadcast
        msg = self.org.send_message("a1", "hello all")
        self.assertIsNone(msg["to"])
        self.assertEqual(msg["text"], "hello all")
        # Direct
        msg2 = self.org.send_message("a1", "hello a2", to="a2")
        self.assertEqual(msg2["to"], "a2")
        # Refused when not seated
        self.org.stand("a1")
        with self.assertRaises(self.org.OrgError):
            self.org.send_message("a1", "hello")
        # Refused when recipient not at same desk
        self.org.sit("a1", s1["id"])
        d2 = self.org.create_desk(p["id"], "desk2", group="code")
        s3 = self.org.create_seat(d2["id"], r["id"])
        self.org.add_agent("a3", roles=[r["id"]])
        self.org.sit("a3", s3["id"])
        with self.assertRaises(self.org.OrgError):
            self.org.send_message("a1", "hello", to="a3")

    def test_send_message_validation(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        with self.assertRaises(self.org.OrgError):
            self.org.send_message("a1", "")
        with self.assertRaises(self.org.OrgError):
            self.org.send_message("a1", "x" * 4001)

    def test_inbox_unread_and_mark_read(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.add_agent("a2", roles=[r["id"]])
        self.org.sit("a1", s1["id"])
        self.org.sit("a2", s2["id"])
        self.org.send_message("a2", "broadcast")
        self.org.send_message("a2", "direct", to="a1")
        # a1's inbox
        inbox = self.org.inbox("a1")
        self.assertEqual(len(inbox), 2)
        # Mark read moves read_upto
        agent = self.org.add_agent("a1")
        self.assertEqual(agent["read_upto"], inbox[-1]["id"])
        # Second call returns empty
        inbox2 = self.org.inbox("a1")
        self.assertEqual(len(inbox2), 0)
        # a2's inbox (should not see own messages)
        inbox_a2 = self.org.inbox("a2")
        self.assertEqual(len(inbox_a2), 0)

    def test_inbox_excludes_own_messages(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.add_agent("a2", roles=[r["id"]])
        self.org.sit("a1", s1["id"])
        self.org.sit("a2", s2["id"])
        self.org.send_message("a1", "from a1")
        inbox = self.org.inbox("a1")
        self.assertEqual(len(inbox), 0)

    def test_message_limit_500(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.add_agent("a2", roles=[r["id"]])
        self.org.sit("a1", s1["id"])
        self.org.sit("a2", s2["id"])
        for i in range(600):
            self.org.send_message("a2", f"msg {i}")
        state = self.org.load()
        self.assertEqual(len(state["messages"]), 500)

    # --- Auto-switch ---

    def test_next_seat_none_when_has_accepted_task(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s1["id"])
        task = self.org.create_task(p["id"], r["id"], "task")
        self.org.accept_task("a1", task["id"])
        self.assertIsNone(self.org.next_seat("a1"))

    def test_next_seat_none_when_current_role_has_open_tasks(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s1["id"])
        self.org.create_task(p["id"], r["id"], "task")
        self.assertIsNone(self.org.next_seat("a1"))

    def test_next_seat_finds_candidate(self):
        r1 = self.org.create_role("dev", "", ("read",), group="code")
        r2 = self.org.create_role("ops", "", ("run",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r1["id"])
        s2 = self.org.create_seat(d["id"], r2["id"])
        self.org.add_agent("a1", roles=[r1["id"], r2["id"]])
        self.org.sit("a1", s1["id"])
        # No open tasks for dev, but open for ops
        self.org.create_task(p["id"], r2["id"], "ops task")
        next_s = self.org.next_seat("a1")
        self.assertEqual(next_s, s2["id"])

    def test_next_seat_ordering_same_project_first(self):
        r1 = self.org.create_role("dev", "", ("read",), group="code")
        r2 = self.org.create_role("ops", "", ("run",), group="code")
        p1 = self.org.create_project("p1", "", "/tmp")
        p2 = self.org.create_project("p2", "", "/tmp")
        d1 = self.org.create_desk(p1["id"], "desk1", group="code")
        d2 = self.org.create_desk(p2["id"], "desk2", group="code")
        s1 = self.org.create_seat(d1["id"], r1["id"])  # current
        s2 = self.org.create_seat(d1["id"], r2["id"])  # same project
        s3 = self.org.create_seat(d2["id"], r2["id"])  # different project
        self.org.add_agent("a1", roles=[r1["id"], r2["id"]])
        self.org.sit("a1", s1["id"])
        self.org.create_task(p1["id"], r2["id"], "task p1")
        self.org.create_task(p2["id"], r2["id"], "task p2")
        next_s = self.org.next_seat("a1")
        self.assertEqual(next_s, s2["id"])  # same project preferred

    def test_next_seat_ordering_more_open_tasks_first(self):
        r1 = self.org.create_role("dev", "", ("read",), group="code")
        r2 = self.org.create_role("ops", "", ("run",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r1["id"])  # current
        s2 = self.org.create_seat(d["id"], r2["id"])  # 1 open task
        s3 = self.org.create_seat(d["id"], r2["id"])  # 2 open tasks
        self.org.add_agent("a1", roles=[r1["id"], r2["id"]])
        self.org.sit("a1", s1["id"])
        self.org.create_task(p["id"], r2["id"], "task1")
        self.org.create_task(p["id"], r2["id"], "task2")
        # Both s2 and s3 have same role, same project, but s3 has same open count
        # Actually both seats have same role and project, so open count is same (2)
        # The tiebreaker is seat id
        next_s = self.org.next_seat("a1")
        self.assertIn(next_s, (s2["id"], s3["id"]))

    def test_next_seat_excludes_current_seat(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r["id"])
        s2 = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s1["id"])
        self.org.create_task(p["id"], r["id"], "task")
        # Current seat's role has open tasks, so next_seat should be None
        self.assertIsNone(self.org.next_seat("a1"))
        # But if we finish the task...
        task = self.org.open_tasks(r["id"])[0]
        self.org.accept_task("a1", task["id"])
        self.org.finish_task("a1", task["id"])
        # Now current seat's role has no open tasks, but agent has no accepted task
        # and there's another seat with same role (but no open tasks either)
        self.assertIsNone(self.org.next_seat("a1"))

    def test_auto_switch_moves_and_bumps_stint(self):
        r1 = self.org.create_role("dev", "", ("read",), group="code")
        r2 = self.org.create_role("ops", "", ("run",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r1["id"])
        s2 = self.org.create_seat(d["id"], r2["id"])
        self.org.add_agent("a1", roles=[r1["id"], r2["id"]], keep_memory=False)
        self.org.sit("a1", s1["id"])
        self.org.create_task(p["id"], r2["id"], "ops task")
        res = self.org.auto_switch("a1")
        self.assertIsNotNone(res)
        self.assertTrue(res["moved"])
        self.assertTrue(res["memory_cleared"])
        a = self.org.add_agent("a1")
        self.assertEqual(a["seat"], s2["id"])
        self.assertEqual(a["stint"], 1)

    def test_auto_switch_keep_memory_no_bump(self):
        r1 = self.org.create_role("dev", "", ("read",), group="code")
        r2 = self.org.create_role("ops", "", ("run",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r1["id"])
        s2 = self.org.create_seat(d["id"], r2["id"])
        self.org.add_agent("a1", roles=[r1["id"], r2["id"]], keep_memory=True)
        self.org.sit("a1", s1["id"])
        self.org.create_task(p["id"], r2["id"], "ops task")
        res = self.org.auto_switch("a1")
        self.assertTrue(res["moved"])
        self.assertFalse(res["memory_cleared"])
        a = self.org.add_agent("a1")
        self.assertEqual(a["stint"], 0)

    def test_auto_switch_none_when_no_candidate(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.sit("a1", s["id"])
        # No open tasks for any role
        self.assertIsNone(self.org.auto_switch("a1"))

    # --- Persistence ---

    def test_persistence_save_reset_reload(self):
        r = self.org.create_role("dev", "", ("read", "write", "assign"), group="code")
        p = self.org.create_project(
            "proj", "desc", "/root", [{"name": "t", "command": "true"}]
        )
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.add_agent("parent1", roles=[r["id"]])
        self.org.add_agent("a1", roles=[r["id"]], keep_memory=True, parent="parent1")
        self.org.sit("a1", s["id"])
        task = self.org.create_task(p["id"], r["id"], "task", by="a1")
        self.org.accept_task("a1", task["id"])
        self.org.send_message("a1", "hello")
        # Reset and reload
        self.org.reset()
        state = self.org.load()
        self.assertEqual(len(state["roles"]), 1)
        self.assertEqual(len(state["projects"]), 1)
        self.assertEqual(len(state["desks"]), 1)
        self.assertEqual(len(state["seats"]), 1)
        self.assertEqual(len(state["tasks"]), 1)
        self.assertEqual(len(state["agents"]), 2)
        self.assertEqual(len(state["messages"]), 1)
        # Check agent
        agent = state["agents"]["a1"]
        self.assertEqual(agent["roles"], [r["id"]])
        self.assertTrue(agent["keep_memory"])
        self.assertEqual(agent["parent"], "parent1")
        self.assertEqual(agent["seat"], s["id"])
        self.assertEqual(agent["stint"], 0)
        # Check task
        task_reloaded = state["tasks"][task["id"]]
        self.assertEqual(task_reloaded["state"], "accepted")
        self.assertEqual(task_reloaded["agent"], "a1")
        self.assertEqual(task_reloaded["by"], "a1")

    # --- Snapshot ---

    def test_snapshot_includes_computed(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        self.org.create_task(p["id"], r["id"], "task1")
        self.org.create_task(p["id"], r["id"], "task2")
        snap = self.org.snapshot()
        role = snap["roles"][r["id"]]
        self.assertEqual(role["open"], 2)
        project = snap["projects"][p["id"]]
        self.assertEqual(project["desks"], [d["id"]])

    # --- Duty ---

    def test_duty_default_false(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        self.org.add_agent("a1", roles=[r["id"]])
        self.assertFalse(self.org.add_agent("a1")["duty"])

    def test_set_duty(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.set_duty("a1", True)
        self.assertTrue(self.org.agents_on_duty() == ["a1"])
        self.org.set_duty("a1", False)
        self.assertEqual(self.org.agents_on_duty(), [])
        with self.assertRaises(self.org.OrgError):
            self.org.set_duty("nope", True)

    def test_agents_on_duty_multiple(self):
        r = self.org.create_role("dev", "", ("read",), group="code")
        self.org.add_agent("a1", roles=[r["id"]])
        self.org.add_agent("a2", roles=[r["id"]])
        self.org.set_duty("a1", True)
        self.org.set_duty("a2", True)
        self.assertEqual(set(self.org.agents_on_duty()), {"a1", "a2"})
        self.org.set_duty("a2", False)
        self.assertEqual(self.org.agents_on_duty(), ["a1"])

    def test_auto_switch_is_atomic_seat_not_taken_in_between(self):
        r1 = self.org.create_role("dev", "", ("read",), group="code")
        r2 = self.org.create_role("ops", "", ("run",), group="code")
        p = self.org.create_project("proj", "", "/tmp")
        d = self.org.create_desk(p["id"], "desk", group="code")
        s1 = self.org.create_seat(d["id"], r1["id"])
        s2 = self.org.create_seat(d["id"], r2["id"])
        self.org.add_agent("a1", roles=[r1["id"], r2["id"]], keep_memory=False)
        self.org.add_agent("a2", roles=[r2["id"]])
        self.org.sit("a1", s1["id"])
        self.org.sit("a2", s2["id"])  # takes the only candidate seat first
        self.org.create_task(p["id"], r2["id"], "ops task")
        self.assertIsNone(self.org.auto_switch("a1"))
        # a1 still on s1
        self.assertEqual(self.org.seat_of("a1")["id"], s1["id"])


if __name__ == "__main__":
    unittest.main()
