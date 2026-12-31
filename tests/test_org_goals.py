"""Unit tests for the goals/spec data layer in glance.org."""

import json
import os
import tempfile
import unittest


class GoalsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GLANCE_STATE"] = self.tmp.name
        from glance import org

        org.reset()
        self.org = org

    def tearDown(self):
        self.tmp.cleanup()

    def _role(self, name="dev", perms=("read", "write", "run")):
        return self.org.create_role(name, "", perms)

    def _agent_in_role(self, aid, role, project_id, desk_name="desk"):
        desks = [
            d
            for d in self.org.snapshot()["desks"].values()
            if d["project"] == project_id
        ]
        desk = desks[0] if desks else self.org.create_desk(project_id, desk_name)
        seat = self.org.create_seat(desk["id"], role["id"])
        self.org.add_agent(aid, roles=[role["id"]])
        self.org.sit(aid, seat["id"])
        return seat

    # --- Versioned description ---

    def test_description_versions_and_diff(self):
        p = self.org.create_project("proj", "Alpha\nBeta\n")
        self.assertEqual(len(p["spec"]["versions"]), 1)
        v1 = p["spec"]["versions"][0]
        self.assertEqual((v1["v"], v1["text"]), (1, "Alpha\nBeta\n"))
        self.assertIsInstance(v1["ts"], float)

        self.org.set_description(p["id"], "Alpha\nBeta\n")
        self.assertEqual(
            len(self.org.snapshot()["projects"][p["id"]]["spec"]["versions"]), 1
        )

        self.org.set_description(p["id"], "Alpha\nGamma\n")
        p2 = self.org.snapshot()["projects"][p["id"]]
        self.assertEqual([v["v"] for v in p2["spec"]["versions"]], [1, 2])
        self.assertEqual(p2["description"], "Alpha\nGamma\n")
        diff = self.org.spec_diff(p["id"], 1)
        self.assertIn("-Beta", diff)
        self.assertIn("+Gamma", diff)
        self.assertIn("description v1", diff)
        self.assertIn("description v2", diff)
        self.assertEqual(self.org.spec_diff(p["id"], 2), "")

        self.org.update_project(p["id"], description="Alpha\nGamma\nDelta\n")
        p3 = self.org.snapshot()["projects"][p["id"]]
        self.assertEqual(len(p3["spec"]["versions"]), 3)
        self.assertIn("+Delta", self.org.spec_diff(p["id"], 2))

    # --- Requirements ---

    def test_requirements_stable_ids_and_retirement(self):
        p = self.org.create_project("proj", "A and B")
        r1 = self.org.add_requirement(p["id"], "Do A", source="A")
        r2 = self.org.add_requirement(p["id"], "Do B", source="B")
        self.assertEqual((r1["id"], r1["since_v"], r1["state"]), ("R1", 1, "active"))
        self.assertEqual(r1["source"], "A")
        self.assertEqual(r2["id"], "R2")

        self.org.retire_requirement(p["id"], "R1")
        r3 = self.org.add_requirement(p["id"], "Do C", source="C")
        self.assertEqual(r3["id"], "R3")
        reqs = self.org.snapshot()["projects"][p["id"]]["requirements"]
        self.assertEqual(reqs["R1"]["state"], "retired")
        self.assertEqual(set(reqs), {"R1", "R2", "R3"})

        upd = self.org.update_requirement(
            p["id"],
            "R2",
            text="Do B well",
            check={"name": "b-check", "command": "true"},
        )
        self.assertEqual(upd["text"], "Do B well")
        self.assertEqual(upd["check"], {"name": "b-check", "command": "true"})
        with self.assertRaises(self.org.OrgError):
            self.org.update_requirement(p["id"], "R9", text="nope")
        with self.assertRaises(self.org.OrgError):
            self.org.update_requirement(
                p["id"], "R2", check={"name": "bad", "command": ""}
            )

    # --- Dependencies ---

    def test_task_depends_validation_cycles_and_accept(self):
        r = self._role()
        p1 = self.org.create_project("one")
        p2 = self.org.create_project("two")
        t1 = self.org.create_task(p1["id"], r["id"], "check R1", kind="check")
        t2 = self.org.create_task(
            p1["id"], r["id"], "build R1", depends=[t1["id"]], kind="build"
        )
        self.assertEqual(t2["depends"], [t1["id"]])
        self.assertEqual(t2["kind"], "build")
        other = self.org.create_task(p2["id"], r["id"], "other")
        with self.assertRaises(self.org.OrgError):
            self.org.create_task(p1["id"], r["id"], "bad dep", depends=[other["id"]])
        with self.assertRaises(self.org.OrgError):
            self.org.create_task(p1["id"], r["id"], "missing dep", depends=["t-nope"])
        with self.assertRaises(self.org.OrgError):
            self.org.create_task(p1["id"], r["id"], "bad kind", kind="wizard")
        with self.assertRaises(self.org.OrgError):
            self.org.create_task(p1["id"], r["id"], "bad req", requirement="R1")

        self._agent_in_role("a1", r, p1["id"])
        with self.assertRaises(self.org.OrgError):
            self.org.accept_task("a1", t2["id"])
        self.org.accept_task("a1", t1["id"])
        self.org.finish_task(
            "a1", t1["id"], run=lambda proj: [{"name": "ok", "ok": True}]
        )
        self.org.accept_task("a1", t2["id"])

        t3 = self.org.create_task(p1["id"], r["id"], "later", depends=[t2["id"]])
        with self.assertRaises(self.org.OrgError):
            self.org.update_task(t2["id"], depends=[t3["id"]])
        with self.assertRaises(self.org.OrgError):
            self.org.update_task(t2["id"], depends=[other["id"]])

    # --- Regression checks ---

    def _finish_build(self, agent, task_id, run):
        self.org.accept_task(agent, task_id)
        return self.org.finish_task(agent, task_id, run=run)

    def test_active_requirement_checks_run_on_finish(self):
        r = self._role()
        p = self.org.create_project(
            "proj", "", "/tmp", [{"name": "base", "command": "true"}]
        )
        self.org.add_requirement(
            p["id"], "A", source="A", check={"name": "a", "command": "true"}
        )
        self.org.add_requirement(
            p["id"], "B", source="B", check={"name": "b", "command": "false"}
        )
        self._agent_in_role("a1", r, p["id"])

        def run(proj):
            return [
                {"name": t["name"], "ok": t["command"] == "true"} for t in proj["tests"]
            ]

        # Rule 4: checks are inactive until each requirement's build task is done.
        reqs = self.org.snapshot()["projects"][p["id"]]["requirements"]
        self.assertFalse(reqs["R1"]["check_active"])
        self.assertFalse(reqs["R2"]["check_active"])
        b1 = self.org.create_task(
            p["id"], r["id"], "build A", kind="build", requirement="R1"
        )
        self.assertTrue(self._finish_build("a1", b1["id"], run)["done"])
        b2 = self.org.create_task(
            p["id"], r["id"], "build B", kind="build", requirement="R2"
        )
        self.assertTrue(self._finish_build("a1", b2["id"], run)["done"])
        reqs = self.org.snapshot()["projects"][p["id"]]["requirements"]
        self.assertTrue(reqs["R1"]["check_active"])
        self.assertTrue(reqs["R2"]["check_active"])

        # A later task runs every active check; the failing R2 check blocks it.
        task = self.org.create_task(p["id"], r["id"], "later work", kind="build")
        self.org.accept_task("a1", task["id"])
        seen = []

        def watch_run(proj):
            seen.append([t["name"] for t in proj["tests"]])
            return [
                {"name": t["name"], "ok": t["command"] == "true"} for t in proj["tests"]
            ]

        out = self.org.finish_task("a1", task["id"], run=watch_run)
        self.assertFalse(out["done"])
        self.assertEqual(seen[0], ["base", "req:R1:a", "req:R2:b"])
        self.assertEqual(self.org.snapshot()["tasks"][task["id"]]["state"], "accepted")

        self.org.retire_requirement(p["id"], "R2")
        out = self.org.finish_task("a1", task["id"], run=watch_run)
        self.assertTrue(out["done"])
        self.assertEqual(seen[1], ["base", "req:R1:a"])

    def test_real_shell_requirement_check_blocks_done(self):
        r = self._role()
        p = self.org.create_project(
            "proj", "", "/tmp", [{"name": "base", "command": "true"}]
        )
        self.org.add_requirement(
            p["id"],
            "Keep file",
            source="Keep",
            check={"name": "file", "command": "test -f /tmp/nonexistent-goals-marker"},
        )
        self._agent_in_role("a1", r, p["id"])
        # The build for R1 finishes while its own check is still inactive...
        build = self.org.create_task(
            p["id"], r["id"], "build keep", kind="build", requirement="R1"
        )
        self.org.accept_task("a1", build["id"])
        self.assertTrue(self.org.finish_task("a1", build["id"])["done"])
        # ...then the real shell check joins the regression suite and blocks later work.
        task = self.org.create_task(p["id"], r["id"], "later work")
        self.org.accept_task("a1", task["id"])
        self.assertFalse(self.org.finish_task("a1", task["id"])["done"])
        self.org.retire_requirement(p["id"], "R1")
        self.assertTrue(self.org.finish_task("a1", task["id"])["done"])

    # --- Template ---

    def test_goals_template_roles_desks_and_separation(self):
        p = self.org.create_project("proj", "Goals", template="goals")
        snap = self.org.snapshot()
        roles = {r["special"]: r for r in snap["roles"].values() if r.get("special")}
        self.assertEqual(set(roles), {"planner", "check_writer", "builder", "guard"})
        self.assertEqual(set(roles["planner"]["permissions"]), {"read", "assign"})
        self.assertEqual(set(roles["guard"]["permissions"]), {"read", "run"})
        self.assertIn("write", roles["check_writer"]["permissions"])
        self.assertIn("write", roles["builder"]["permissions"])
        for special, role in roles.items():
            self.assertTrue(role["description"], special)

        desks = {
            d["name"]: d["id"]
            for d in snap["desks"].values()
            if d["project"] == p["id"]
        }
        self.assertEqual(set(desks), {"Spec", "Build"})
        seats = [
            s
            for s in snap["seats"].values()
            if snap["desks"][s["desk"]]["project"] == p["id"]
        ]
        self.assertEqual(len(seats), 4)
        by_role = {s["role"]: s for s in seats}
        self.assertEqual(
            snap["desks"][by_role[roles["planner"]["id"]]["desk"]]["name"], "Spec"
        )
        self.assertEqual(
            snap["desks"][by_role[roles["check_writer"]["id"]]["desk"]]["name"], "Spec"
        )
        self.assertEqual(
            snap["desks"][by_role[roles["builder"]["id"]]["desk"]]["name"], "Build"
        )
        self.assertEqual(
            snap["desks"][by_role[roles["guard"]["id"]]["desk"]]["name"], "Build"
        )

        for aid, special in [
            ("planner", "planner"),
            ("checker", "check_writer"),
            ("builder", "builder"),
            ("guard", "guard"),
        ]:
            self.org.add_agent(aid, roles=[roles[special]["id"]])
            self.org.sit(aid, by_role[roles[special]["id"]]["id"])
        self.assertTrue(self.org.can_talk("planner", "checker"))
        self.assertTrue(self.org.can_talk("builder", "guard"))
        self.assertFalse(self.org.can_talk("checker", "builder"))
        self.assertFalse(self.org.can_talk("planner", "builder"))

        with self.assertRaises(self.org.OrgError):
            self.org.create_project("bad", template="unknown")

    # --- Review step ---

    def _goals_agents(self, project_id):
        snap = self.org.snapshot()
        roles = {r["special"]: r for r in snap["roles"].values() if r.get("special")}
        seats = {
            s["role"]: s
            for s in snap["seats"].values()
            if snap["desks"][s["desk"]]["project"] == project_id
        }
        for aid, special in [("builder", "builder"), ("guard", "guard")]:
            self.org.add_agent(aid, roles=[roles[special]["id"]])
            self.org.sit(aid, seats[roles[special]["id"]]["id"])
        return roles

    def test_review_step_ok_and_rejection(self):
        p = self.org.create_project("proj", "Build X", template="goals")
        roles = self._goals_agents(p["id"])
        task = self.org.create_task(
            p["id"], roles["builder"]["id"], "build X", kind="build"
        )
        self.org.accept_task("builder", task["id"])
        out = self.org.finish_task(
            "builder", task["id"], run=lambda proj: [{"name": "ok", "ok": True}]
        )
        self.assertFalse(out["done"])
        self.assertEqual(out["state"], "review")
        review = out["review"]
        self.assertEqual(review["kind"], "review")
        self.assertEqual(review["role"], roles["guard"]["id"])
        self.assertEqual(review["depends"], [])
        self.assertEqual(review["reviews"], task["id"])
        self.assertEqual(self.org.snapshot()["tasks"][task["id"]]["state"], "review")

        with self.assertRaises(self.org.OrgError):
            self.org.review_verdict("builder", review["id"], True)
        self.org.accept_task("guard", review["id"])
        rejected = self.org.review_verdict("guard", review["id"], False, "R2 broken")
        self.assertEqual(rejected["state"], "accepted")
        self.assertEqual(rejected["agent"], "builder")
        self.assertEqual(rejected["findings"], "R2 broken")
        self.assertEqual(self.org.snapshot()["tasks"][review["id"]]["state"], "done")

        # Builder fixes and finishes again; guard approves
        out2 = self.org.finish_task(
            "builder", task["id"], run=lambda proj: [{"name": "ok", "ok": True}]
        )
        review2 = out2["review"]
        self.org.accept_task("guard", review2["id"])
        approved = self.org.review_verdict("guard", review2["id"], True, "looks good")
        self.assertEqual(approved["state"], "done")
        self.assertEqual(approved["reviewed_by"], review2["id"])

    def test_finish_without_guard_role_still_goes_straight_to_done(self):
        r = self._role()
        p = self.org.create_project("proj")
        self._agent_in_role("a1", r, p["id"])
        task = self.org.create_task(p["id"], r["id"], "plain task")
        self.org.accept_task("a1", task["id"])
        out = self.org.finish_task("a1", task["id"], run=lambda proj: [])
        self.assertTrue(out["done"])
        self.assertEqual(out["state"], "done")
        self.assertNotIn("review", out)

    # --- Project questions ---

    def test_ask_and_answer_appends_clarification_version(self):
        p = self.org.create_project("proj", "Build X")
        self.org.add_agent("a1", roles=[])
        q = self.org.ask(p["id"], "a1", "Which port?")
        self.assertEqual(q["id"], "q-1")
        self.assertIsNone(q["answer"])
        answered = self.org.answer(p["id"], q["id"], "Port 8080")
        self.assertEqual(answered["answer"], "Port 8080")
        proj = self.org.snapshot()["projects"][p["id"]]
        self.assertEqual(len(proj["spec"]["versions"]), 2)
        self.assertIn("Clarification (Q1): Port 8080", proj["description"])
        self.assertIn("+Clarification (Q1): Port 8080", self.org.spec_diff(p["id"], 1))
        with self.assertRaises(self.org.OrgError):
            self.org.answer("p-nope", q["id"], "x")
        with self.assertRaises(self.org.OrgError):
            self.org.answer(p["id"], "q-99", "x")

    # --- Round 2 helpers ---

    def _goals_roles_seats(self, project_id):
        snap = self.org.snapshot()
        roles = {r["special"]: r for r in snap["roles"].values() if r.get("special")}
        seats = {}
        for seat in snap["seats"].values():
            desk = snap["desks"].get(seat["desk"])
            if desk and desk["project"] == project_id:
                special = snap["roles"][seat["role"]].get("special")
                seats[special] = seat
        return roles, seats

    def _seat_special(self, aid, special, roles, seats):
        self.org.add_agent(aid, roles=[roles[special]["id"]])
        return self.org.sit(aid, seats[special]["id"])

    @staticmethod
    def _ok_run(proj):
        return [{"name": "ok", "ok": True}]

    # --- Rule 1: description suggestions ---

    def test_description_suggestions_agent_proposes_user_decides(self):
        p = self.org.create_project("proj", "Current description", template="goals")
        self.org.add_agent("planner", roles=[])
        with self.assertRaises(self.org.OrgError):
            self.org.suggest_description(p["id"], "ghost", "x", "y")

        sug = self.org.suggest_description(
            p["id"], "planner", "Better description", "clearer wording"
        )
        self.assertEqual(
            set(sug), {"id", "agent", "text", "why", "ts", "state"}
        )
        self.assertEqual(sug["agent"], "planner")
        self.assertEqual(sug["text"], "Better description")
        self.assertEqual(sug["why"], "clearer wording")
        self.assertEqual(sug["state"], "pending")
        self.assertIsInstance(sug["ts"], float)

        # Reject: recorded, description and version history untouched.
        rejected = self.org.decide_suggestion(p["id"], sug["id"], False)
        self.assertEqual(rejected["state"], "rejected")
        proj = self.org.snapshot()["projects"][p["id"]]
        self.assertEqual(proj["description"], "Current description")
        self.assertEqual(len(proj["spec"]["versions"]), 1)
        with self.assertRaises(self.org.OrgError):
            self.org.decide_suggestion(p["id"], sug["id"], True)

        # Accept: the suggested text becomes a new spec version.
        sug2 = self.org.suggest_description(
            p["id"], "planner", "Accepted text", "why two"
        )
        accepted = self.org.decide_suggestion(p["id"], sug2["id"], True)
        self.assertEqual(accepted["state"], "accepted")
        proj = self.org.snapshot()["projects"][p["id"]]
        self.assertEqual(proj["description"], "Accepted text")
        self.assertEqual(proj["spec"]["versions"][-1]["text"], "Accepted text")
        self.assertEqual(len(proj["spec"]["versions"]), 2)
        with self.assertRaises(self.org.OrgError):
            self.org.decide_suggestion(p["id"], "sug-nope", True)

    # --- Rule 2: guard rejection cap ---

    def test_three_guard_rejections_block_and_answer_unblocks(self):
        p = self.org.create_project("proj", "Build X", template="goals")
        roles, seats = self._goals_roles_seats(p["id"])
        self._seat_special("builder", "builder", roles, seats)
        self._seat_special("guard", "guard", roles, seats)
        task = self.org.create_task(
            p["id"], roles["builder"]["id"], "build X", kind="build"
        )

        verdict = None
        for i in range(1, 4):
            if i == 1:
                self.org.accept_task("builder", task["id"])
            out = self.org.finish_task("builder", task["id"], run=self._ok_run)
            self.assertEqual(out["state"], "review")
            review = out["review"]
            self.org.accept_task("guard", review["id"])
            verdict = self.org.review_verdict(
                "guard", review["id"], False, f"findings round {i}"
            )
            if i < 3:
                self.assertEqual(verdict["state"], "accepted")
                self.assertEqual(verdict["rejections"], i)
        self.assertEqual(verdict["state"], "blocked")
        blocked = self.org.snapshot()["tasks"][task["id"]]
        self.assertEqual(blocked["state"], "blocked")
        self.assertEqual(blocked["rejections"], 3)

        # A project question quotes the last findings and is linked to the task.
        qs = [q for q in self.org.snapshot()["questions"] if q["project"] == p["id"]]
        self.assertEqual(len(qs), 1)
        q = qs[0]
        self.assertIn("findings round 3", q["text"])
        self.assertEqual(q["unblock_task"], task["id"])

        # The user's answer appends the clarification and unblocks to the open queue.
        answered = self.org.answer(p["id"], q["id"], "do it the new way")
        self.assertEqual(answered["answer"], "do it the new way")
        unblocked = self.org.snapshot()["tasks"][task["id"]]
        self.assertEqual(unblocked["state"], "open")
        self.assertIsNone(unblocked["agent"])
        proj = self.org.snapshot()["projects"][p["id"]]
        self.assertIn("Clarification (Q1): do it the new way", proj["description"])
        self.org.accept_task("builder", task["id"])
        self.assertEqual(
            self.org.snapshot()["tasks"][task["id"]]["state"], "accepted"
        )

    # --- Rule 3: automatic retirement and remove tasks ---

    def test_removed_source_retires_and_queues_remove_task(self):
        p = self.org.create_project(
            "proj", "Keep this line\nRemove this feature now\n", template="goals"
        )
        roles, _seats = self._goals_roles_seats(p["id"])
        self.org.add_requirement(p["id"], "Remove feature", source="Remove this feature now")

        self.org.set_description(p["id"], "Keep this line\n")

        proj = self.org.snapshot()["projects"][p["id"]]
        self.assertEqual(proj["requirements"]["R1"]["state"], "retired")
        remove_tasks = [
            t
            for t in self.org.snapshot()["tasks"].values()
            if t["project"] == p["id"] and t["kind"] == "remove"
        ]
        self.assertEqual(len(remove_tasks), 1)
        rt = remove_tasks[0]
        self.assertEqual(rt["requirement"], "R1")
        self.assertEqual(rt["title"], "Remove R1: Remove feature")
        self.assertEqual(rt["role"], roles["builder"]["id"])

        # An unchanged description must not create a duplicate remove task.
        self.org.set_description(p["id"], "Keep this line\n")
        again = [
            t
            for t in self.org.snapshot()["tasks"].values()
            if t["project"] == p["id"] and t["kind"] == "remove"
        ]
        self.assertEqual(len(again), 1)

    def test_removed_source_without_special_role_uses_project_role(self):
        r = self._role()
        p = self.org.create_project("proj", "Hello world\nBye now\n")
        self._agent_in_role("a1", r, p["id"])
        self.org.add_requirement(p["id"], "Bye feature", source="Bye now")
        self.org.set_description(p["id"], "Hello world\n")
        remove_tasks = [
            t
            for t in self.org.snapshot()["tasks"].values()
            if t["project"] == p["id"] and t["kind"] == "remove"
        ]
        self.assertEqual(len(remove_tasks), 1)
        self.assertEqual(remove_tasks[0]["role"], r["id"])
        self.assertEqual(remove_tasks[0]["title"], "Remove R1: Bye feature")

    def test_source_still_present_is_not_retired(self):
        p = self.org.create_project("proj", "Alpha Beta")
        self.org.add_requirement(p["id"], "Do alpha", source="Alpha")
        self.org.set_description(p["id"], "Alpha Beta Gamma")
        proj = self.org.snapshot()["projects"][p["id"]]
        self.assertEqual(proj["requirements"]["R1"]["state"], "active")
        self.assertFalse(
            [
                t
                for t in self.org.snapshot()["tasks"].values()
                if t["project"] == p["id"] and t["kind"] == "remove"
            ]
        )

    # --- Rule 4: test-first activation and check-task exemption ---

    def test_check_task_never_blocked_by_its_own_check(self):
        r = self._role()
        p = self.org.create_project("proj", "", "/tmp")
        self.org.add_requirement(
            p["id"],
            "R thing",
            source="R",
            check={"name": "r", "command": "false"},
        )
        # Separate checker and builder agents: rule 6c bars a builder from checks.
        desk = self.org.create_desk(p["id"], "desk")
        checker_seat = self.org.create_seat(desk["id"], r["id"])
        builder_seat = self.org.create_seat(desk["id"], r["id"])
        self.org.add_agent("checker", roles=[r["id"]])
        self.org.add_agent("builder", roles=[r["id"]])
        self.org.sit("checker", checker_seat["id"])
        self.org.sit("builder", builder_seat["id"])
        seen = []

        def recording_run(proj):
            names = [t["name"] for t in proj["tests"]]
            seen.append(names)
            return [{"name": t["name"], "ok": True} for t in proj["tests"]]

        # Before the build exists the check is inactive, so ordinary work runs neither
        # the not-yet-active check nor anything else (project has no base tests).
        probe = self.org.create_task(p["id"], r["id"], "early ordinary work")
        self.org.accept_task("builder", probe["id"])
        out = self.org.finish_task("builder", probe["id"], run=recording_run)
        self.assertTrue(out["done"])
        self.assertEqual(seen[-1], [])

        # Red phase: the check task finishes while R1's check is inactive.
        check_task = self.org.create_task(
            p["id"], r["id"], "write check", kind="check", requirement="R1"
        )
        self.org.accept_task("checker", check_task["id"])
        out = self.org.finish_task("checker", check_task["id"], run=recording_run)
        self.assertTrue(out["done"])
        self.assertNotIn("req:R1:r", seen[0])

        # The build for R1 completes and activates the check.
        build = self.org.create_task(
            p["id"], r["id"], "build R1", kind="build", requirement="R1"
        )
        self.org.accept_task("builder", build["id"])
        self.assertTrue(
            self.org.finish_task("builder", build["id"], run=recording_run)["done"]
        )
        self.assertTrue(
            self.org.snapshot()["projects"][p["id"]]["requirements"]["R1"][
                "check_active"
            ]
        )

        # A later rewrite of the same check is still exempt from its own check.
        rewrite = self.org.create_task(
            p["id"], r["id"], "rewrite check", kind="check", requirement="R1"
        )
        self.org.accept_task("checker", rewrite["id"])
        out = self.org.finish_task("checker", rewrite["id"], run=recording_run)
        self.assertTrue(out["done"])
        self.assertNotIn("req:R1:r", seen[-1])

        # Ordinary later work is blocked by the now-active failing check.
        other = self.org.create_task(p["id"], r["id"], "other work")
        self.org.accept_task("builder", other["id"])

        def strict_run(proj):
            return [
                {"name": t["name"], "ok": t["command"] != "false"}
                for t in proj["tests"]
            ]

        out = self.org.finish_task("builder", other["id"], run=strict_run)
        self.assertFalse(out["done"])

    # --- Rule 5: check tasks skip the guard; user rejects checks ---

    def test_check_task_skips_guard_and_user_reject_reopens_and_clears(self):
        p = self.org.create_project("proj", "Spec", template="goals")
        roles, seats = self._goals_roles_seats(p["id"])
        self._seat_special("checker", "check_writer", roles, seats)
        self._seat_special("guard", "guard", roles, seats)
        self.org.add_requirement(
            p["id"], "R thing", source="Spec", check={"name": "r", "command": "true"}
        )
        ct = self.org.create_task(
            p["id"],
            roles["check_writer"]["id"],
            "write R check",
            kind="check",
            requirement="R1",
        )
        self.org.accept_task("checker", ct["id"])
        out = self.org.finish_task("checker", ct["id"], run=self._ok_run)
        self.assertTrue(out["done"])
        self.assertEqual(out["state"], "done")
        self.assertNotIn("review", out)
        proj = self.org.snapshot()["projects"][p["id"]]
        self.assertIn(ct["id"], proj["new_checks"])
        self.assertFalse(
            [t for t in self.org.snapshot()["tasks"].values() if t.get("reviews") == ct["id"]]
        )

        # Only check tasks can be rejected through this path.
        build_like = self.org.create_task(
            p["id"], roles["builder"]["id"], "build", kind="build"
        )
        with self.assertRaises(self.org.OrgError):
            self.org.user_reject_check(p["id"], build_like["id"], "nope")

        rejected = self.org.user_reject_check(
            p["id"], ct["id"], "asserts the wrong thing"
        )
        self.assertEqual(rejected["state"], "open")
        self.assertEqual(rejected["reject_reason"], "asserts the wrong thing")
        self.assertEqual(rejected["findings"], "asserts the wrong thing")
        proj = self.org.snapshot()["projects"][p["id"]]
        self.assertNotIn(ct["id"], proj["new_checks"])
        self.assertIsNone(proj["requirements"]["R1"]["check"])
        self.assertFalse(proj["requirements"]["R1"]["check_active"])

        # The writer can take the reopened task again.
        self.org.accept_task("checker", ct["id"])
        self.assertEqual(
            self.org.snapshot()["tasks"][ct["id"]]["state"], "accepted"
        )

    # --- Rule 6a: isolated check-writer context ---

    def test_context_for_check_writer_hides_builder_side(self):
        p = self.org.create_project(
            "proj", "SPEC_DESC_MARKER build the thing", template="goals"
        )
        roles, seats = self._goals_roles_seats(p["id"])
        self._seat_special("checker", "check_writer", roles, seats)
        self._seat_special("builder", "builder", roles, seats)
        self._seat_special("guard", "guard", roles, seats)
        self.org.add_requirement(p["id"], "REQ_MARKER requirement", source="SPEC_DESC_MARKER")
        planned = self.org.plan_requirement(p["id"], "R1")
        check_id = planned["check"]["id"]

        # Plant builder-side secrets: a build task, guard findings, desk message, question.
        secret_build = self.org.create_task(
            p["id"],
            roles["builder"]["id"],
            "BUILD_TITLE_SECRET",
            "BUILD_BODY_SECRET",
            kind="build",
        )
        self.org.accept_task("builder", secret_build["id"])
        out = self.org.finish_task("builder", secret_build["id"], run=self._ok_run)
        review = out["review"]
        self.org.accept_task("guard", review["id"])
        self.org.review_verdict("guard", review["id"], False, "GUARD_FINDINGS_SECRET")
        self.org.send_message("builder", "BUILD_MSG_SECRET")
        self.org.ask(p["id"], "builder", "QUESTION_SECRET dispute text", about="R1")

        ctx = self.org.context_for("checker")
        self.assertEqual(
            set(ctx.keys()), {"description", "versions", "requirements", "task"}
        )
        blob = json.dumps(ctx)
        self.assertIn("SPEC_DESC_MARKER", blob)
        self.assertIn("REQ_MARKER", blob)
        self.assertIn(check_id, blob)
        self.assertEqual(ctx["task"]["id"], check_id)
        for secret in (
            "BUILD_TITLE_SECRET",
            "BUILD_BODY_SECRET",
            "GUARD_FINDINGS_SECRET",
            "BUILD_MSG_SECRET",
            "QUESTION_SECRET",
        ):
            self.assertNotIn(secret, blob, f"checker context leaked {secret}")

    # --- Rule 6b: plan_requirement strict order ---

    def test_plan_requirement_check_first_and_build_waits(self):
        p = self.org.create_project("proj", "Spec", template="goals")
        roles, seats = self._goals_roles_seats(p["id"])
        self._seat_special("checker", "check_writer", roles, seats)
        self._seat_special("builder", "builder", roles, seats)
        self.org.add_requirement(p["id"], "R one", source="Spec")

        plan = self.org.plan_requirement(p["id"], "R1")
        ct, bt = plan["check"], plan["build"]
        self.assertEqual(ct["kind"], "check")
        self.assertEqual(ct["requirement"], "R1")
        self.assertEqual(ct["role"], roles["check_writer"]["id"])
        self.assertEqual(bt["kind"], "build")
        self.assertEqual(bt["requirement"], "R1")
        self.assertEqual(bt["role"], roles["builder"]["id"])
        self.assertEqual(bt["depends"], [ct["id"]])
        self.assertLessEqual(ct["created"], bt["created"])

        with self.assertRaises(self.org.OrgError):
            self.org.accept_task("builder", bt["id"])
        self.org.accept_task("checker", ct["id"])
        self.org.finish_task("checker", ct["id"], run=self._ok_run)
        self.assertEqual(self.org.snapshot()["tasks"][ct["id"]]["state"], "done")
        self.org.accept_task("builder", bt["id"])
        self.assertEqual(self.org.snapshot()["tasks"][bt["id"]]["state"], "accepted")

    # --- Rule 6c: builders never become the project's check writer ---

    def test_builder_refused_check_seat_and_check_tasks_across_wipe(self):
        p = self.org.create_project("proj", "Spec", template="goals")
        roles, seats = self._goals_roles_seats(p["id"])
        self._seat_special("builder", "builder", roles, seats)
        build = self.org.create_task(
            p["id"], roles["builder"]["id"], "build", kind="build"
        )
        self.org.accept_task("builder", build["id"])
        self.assertIn(
            "builder", self.org.snapshot()["projects"][p["id"]]["builders"]
        )

        # sit() refuses the check-writer seat even with the role granted.
        self.org.grant_role("builder", roles["check_writer"]["id"])
        with self.assertRaises(self.org.OrgError):
            self.org.sit("builder", seats["check_writer"]["id"])
        self.assertEqual(self.org.seat_of("builder")["id"], seats["builder"]["id"])

        # Release the build so the one-accepted-task rule is not what blocks next.
        self.org.release_task("builder", build["id"])

        # accept_task refuses a kind="check" task to a project builder on its own.
        check_like = self.org.create_task(
            p["id"], roles["builder"]["id"], "check disguised", kind="check"
        )
        with self.assertRaises(self.org.OrgError):
            self.org.accept_task("builder", check_like["id"])

        # The record survives a memory-wiping seat move.
        seat2 = self.org.create_seat(
            seats["builder"]["desk"], roles["builder"]["id"]
        )
        moved = self.org.sit("builder", seat2["id"])
        self.assertTrue(moved["memory_cleared"])
        self.assertIn(
            "builder", self.org.snapshot()["projects"][p["id"]]["builders"]
        )
        with self.assertRaises(self.org.OrgError):
            self.org.sit("builder", seats["check_writer"]["id"])

        # And a full state reset/reload (restart) keeps it.
        self.org.reset()
        self.org.load()
        self.assertIn(
            "builder", self.org.snapshot()["projects"][p["id"]]["builders"]
        )

    # --- Rule 6d: changed requirement gets a fresh check writer ---

    def test_changed_requirement_new_check_excludes_previous_writers(self):
        p = self.org.create_project("proj", "Spec", template="goals")
        roles, seats = self._goals_roles_seats(p["id"])
        self._seat_special("checker1", "check_writer", roles, seats)
        self.org.add_requirement(p["id"], "R one", source="Spec")

        plan1 = self.org.plan_requirement(p["id"], "R1")
        c1 = plan1["check"]
        self.assertEqual(c1["not_by"], [])
        self.org.accept_task("checker1", c1["id"])
        self.org.finish_task("checker1", c1["id"], run=self._ok_run)
        self.assertEqual(
            self.org.snapshot()["projects"][p["id"]]["requirements"]["R1"][
                "check_writers"
            ],
            ["checker1"],
        )

        self.org.update_requirement(p["id"], "R1", text="R one changed")
        plan2 = self.org.plan_requirement(p["id"], "R1")
        c2 = plan2["check"]
        self.assertEqual(c2["not_by"], ["checker1"])
        with self.assertRaises(self.org.OrgError):
            self.org.accept_task("checker1", c2["id"])

        # A fresh writer can take the new check task.
        self.org.stand("checker1")
        self._seat_special("checker2", "check_writer", roles, seats)
        accepted = self.org.accept_task("checker2", c2["id"])
        self.assertEqual(accepted["agent"], "checker2")

    # --- Rule 6e: disputes are questions; only the answer reaches the check side ---

    def test_builder_dispute_question_reaches_checker_only_as_description(self):
        p = self.org.create_project("proj", "Spec", template="goals")
        roles, seats = self._goals_roles_seats(p["id"])
        self._seat_special("checker", "check_writer", roles, seats)
        self._seat_special("builder", "builder", roles, seats)
        self.org.add_requirement(p["id"], "R one", source="Spec")

        q = self.org.ask(
            p["id"], "builder", "the check contradicts the code", about="R1"
        )
        self.assertEqual(q["about"], "R1")
        ctx0 = self.org.context_for("checker")
        self.assertNotIn("contradicts the code", json.dumps(ctx0))

        self.org.answer(p["id"], q["id"], "clarify the rule this way")
        ctx = self.org.context_for("checker")
        blob = json.dumps(ctx)
        self.assertIn("Clarification (Q1): clarify the rule this way", blob)
        self.assertIn("clarify the rule this way", blob)
        self.assertNotIn("contradicts the code", blob)
        self.assertNotIn("questions", ctx)


if __name__ == "__main__":
    unittest.main()
