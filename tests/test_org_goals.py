"""Unit tests for the goals/spec data layer in glance.org."""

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
        task = self.org.create_task(p["id"], r["id"], "build", kind="build")
        self.org.accept_task("a1", task["id"])

        seen = []

        def run(proj):
            seen.append([t["name"] for t in proj["tests"]])
            return [
                {"name": t["name"], "ok": t["command"] == "true"} for t in proj["tests"]
            ]

        out = self.org.finish_task("a1", task["id"], run=run)
        self.assertFalse(out["done"])
        self.assertEqual(seen[0], ["base", "req:R1:a", "req:R2:b"])
        self.assertEqual(self.org.snapshot()["tasks"][task["id"]]["state"], "accepted")

        self.org.retire_requirement(p["id"], "R2")
        out = self.org.finish_task("a1", task["id"], run=run)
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
        task = self.org.create_task(p["id"], r["id"], "build")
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


if __name__ == "__main__":
    unittest.main()
