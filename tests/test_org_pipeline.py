import os, tempfile, unittest

class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["GLANCE_STATE"] = self.tmp.name
        from glance import org
        org.reset()
        self.org = org

    def tearDown(self):
        self.tmp.cleanup()

    def _mk_project(self, name="p", root=None):
        root = root or self.tmp.name
        return self.org.create_project(name, "desc", root, template="pipeline")

    def _seat_agent(self, aid, group, project_id):
        snap = self.org.snapshot()
        role = next(r for r in snap["roles"].values() if r.get("group")==group)
        seat = next(s for s in snap["seats"].values() if s["role"]==role["id"] and snap["desks"][s["desk"]]["project"]==project_id)
        self.org.add_agent(aid, roles=[role["id"]])
        self.org.sit(aid, seat["id"])
        return role, seat

    # --- groups ---

    def test_role_requires_group(self):
        with self.assertRaises(self.org.OrgError):
            self.org.create_role("r", "", ("read",))

    def test_desk_requires_group_and_seat_mismatch(self):
        p = self.org.create_project("p", "", self.tmp.name)
        with self.assertRaises(self.org.OrgError):
            self.org.create_desk(p["id"], "d")
        r = self.org.create_role("r", "", ("read",), group="code")
        d = self.org.create_desk(p["id"], "d", group="spec")
        with self.assertRaises(self.org.OrgError):
            self.org.create_seat(d["id"], r["id"])

    def test_legacy_role_desk_without_group_refused_on_sit(self):
        # simulate legacy by mutating stored state
        p = self.org.create_project("p", "", self.tmp.name)
        r = self.org.create_role("r", "", ("read",), group="code")
        d = self.org.create_desk(p["id"], "d", group="code")
        s = self.org.create_seat(d["id"], r["id"])
        a = self.org.add_agent("a", roles=[r["id"]])
        # make role/desk legacy in storage
        self.org.load()
        self.org._org["roles"][r["id"]]["group"] = None
        self.org._org["desks"][d["id"]]["group"] = None
        self.org.save(); self.org.reset(); self.org.load()
        with self.assertRaises(self.org.OrgError):
            self.org.sit("a", s["id"])

    def test_agent_group_permanent_and_cross_group_refused(self):
        p = self._mk_project()
        code_role = next(r for r in self.org.snapshot()["roles"].values() if r.get("group")=="code")
        spec_role = next(r for r in self.org.snapshot()["roles"].values() if r.get("group")=="spec")
        self.org.add_agent("a", roles=[code_role["id"]])
        self.assertEqual(self.org.snapshot()["agents"]["a"]["group"], "code")
        with self.assertRaises(self.org.OrgError):
            self.org.grant_role("a", spec_role["id"])
        # group remains even after revoke
        self.org.revoke_role("a", code_role["id"])
        self.assertEqual(self.org.snapshot()["agents"]["a"]["group"], "code")
        # cannot grant other group after revoke
        with self.assertRaises(self.org.OrgError):
            self.org.grant_role("a", spec_role["id"])

    def test_next_seat_only_within_group(self):
        p = self._mk_project()
        # create two code desks with open tasks
        code_role = next(r for r in self.org.snapshot()["roles"].values() if r.get("group")=="code")
        spec_role = next(r for r in self.org.snapshot()["roles"].values() if r.get("group")=="spec")
        d2 = self.org.create_desk(p["id"], "code2", group="code")
        s2 = self.org.create_seat(d2["id"], code_role["id"])
        # add spec seat
        dspec = next(d for d in self.org.snapshot()["desks"].values() if d["project"]==p["id"] and d.get("group")=="spec")
        sspec = next(s for s in self.org.snapshot()["seats"].values() if s["desk"]==dspec["id"])
        # tasks for both
        self.org.create_task(p["id"], code_role["id"], "code task")
        self.org.create_task(p["id"], spec_role["id"], "spec task")
        a = self.org.add_agent("a", roles=[code_role["id"]])
        self.org.sit("a", s2["id"])
        # next seat should be None or a code seat, never spec
        ns = self.org.next_seat("a")
        if ns is not None:
            snap = self.org.snapshot()
            seat = snap["seats"][ns]
            role = snap["roles"][seat["role"]]
            self.assertEqual(role["group"], "code")

    # --- file ownership / layers / access ---

    def test_file_owner_deepest_root_and_same_root_conflict(self):
        root = os.path.join(self.tmp.name, "repo")
        os.makedirs(os.path.join(root, "sub"), exist_ok=True)
        p1 = self.org.create_project("p1", "", root, paths=["*.py"])
        p2 = self.org.create_project("p2", "", root, paths=["*.py"])  # same root same glob
        f = os.path.join(root, "a.py")
        open(f,'w').close()
        with self.assertRaises(self.org.OrgError):
            self.org.file_owner(f)
        # nested deeper root wins
        p3 = self.org.create_project("p3", "", os.path.join(root, "sub"))
        f2 = os.path.join(root, "sub", "b.py")
        open(f2,'w').close()
        self.assertEqual(self.org.file_owner(f2), p3["id"])

    def test_layer_of_and_access_for(self):
        root = os.path.join(self.tmp.name, "proj")
        os.makedirs(os.path.join(root, "laws"), exist_ok=True)
        os.makedirs(os.path.join(root, "tests"), exist_ok=True)
        os.makedirs(os.path.join(root, "docs"), exist_ok=True)
        for name in ["laws/L1.bend", "tests/t1.py", "docs/readme.md", "main.py"]:
            open(os.path.join(root, name),'w').close()
        p = self.org.create_project("p", "", root, template="pipeline")
        self.assertEqual(self.org.layer_of(p["id"], os.path.join(root, "laws/L1.bend")), "laws")
        self.assertEqual(self.org.layer_of(p["id"], os.path.join(root, "tests/t1.py")), "tests")
        self.assertEqual(self.org.layer_of(p["id"], os.path.join(root, "docs/readme.md")), "docs")
        self.assertEqual(self.org.layer_of(p["id"], os.path.join(root, "main.py")), "code")
        # access for code agent
        code_role = next(r for r in self.org.snapshot()["roles"].values() if r.get("group")=="code")
        code_seat = next(s for s in self.org.snapshot()["seats"].values() if s["role"]==code_role["id"] and self.org.snapshot()["desks"][s["desk"]]["project"]==p["id"])
        self.org.add_agent("coder", roles=[code_role["id"]])
        self.org.sit("coder", code_seat["id"])
        acc = {a["path"]: a["mode"] for a in self.org.access_for("coder")}
        self.assertEqual(acc[os.path.normpath(os.path.join(root, "main.py"))], "rw")
        self.assertEqual(acc[os.path.normpath(os.path.join(root, "laws/L1.bend"))], "ro")
        self.assertEqual(acc[os.path.normpath(os.path.join(root, "docs/readme.md"))], "none")

    # --- check command ---

    def test_check_replaces_tests_and_finish_uses_run_with_synthesized_tests(self):
        root = self.tmp.name
        p = self.org.create_project("p", "", root, tests=[{"name":"a","command":"echo hi"}])
        self.assertEqual(p["check"], "echo hi")
        p2 = self._mk_project(root=os.path.join(root, "p2"))
        # finish_task should pass synthesized tests to run
        code_role = next(r for r in self.org.snapshot()["roles"].values() if r.get("group")=="code")
        seat = next(s for s in self.org.snapshot()["seats"].values() if s["role"]==code_role["id"] and self.org.snapshot()["desks"][s["desk"]]["project"]==p2["id"])
        self.org.add_agent("coder", roles=[code_role["id"]])
        self.org.sit("coder", seat["id"])
        t = self.org.create_task(p2["id"], code_role["id"], "do", kind="build")
        self.org.accept_task("coder", t["id"])
        seen = {}
        def run(proj):
            seen["tests"] = proj.get("tests")
            return [{"name":"check","ok":True,"output":""}]
        self.org.finish_task("coder", t["id"], run=run)
        self.assertEqual(seen["tests"], [{"name":"check","command":p2["check"]}])

    # --- approval / reject / request_change / drafts ---

    def test_proposed_task_approval_and_spec_reject_quote(self):
        p = self._mk_project()
        spec_role = next(r for r in self.org.snapshot()["roles"].values() if r.get("group")=="spec")
        t = self.org.create_task(p["id"], spec_role["id"], "law", kind="law", proposed=True)
        self.assertEqual(t["state"], "proposed")
        # approve task exists
        tasks = self.org.snapshot()["tasks"]
        approves = [x for x in tasks.values() if x.get("kind")=="approve" and x.get("reviews")==t["id"]]
        self.assertEqual(len(approves), 1)
        # reject with bad quote for spec role
        with self.assertRaises(self.org.OrgError):
            self.org.reject_task(approves[0]["id"], [{"quote":"not in desc","why":"bad"}])
        # reject with good quote (desc is "desc")
        self.org.reject_task(approves[0]["id"], [{"quote":"desc","why":"ok"}])
        self.assertEqual(self.org.snapshot()["tasks"][t["id"]]["state"], "rejected")

    def test_request_change_and_drafts(self):
        p = self._mk_project()
        align = next(r for r in self.org.snapshot()["roles"].values() if r.get("group")=="alignment")
        planning = next(r for r in self.org.snapshot()["roles"].values() if r.get("group")=="planning")
        self.org.add_agent("al", roles=[align["id"]])
        self.org.add_agent("pl", roles=[planning["id"]])
        with self.assertRaises(self.org.OrgError):
            self.org.request_change("pl", p["id"], "please change")
        req = self.org.request_change("al", p["id"], "please change")
        self.assertEqual(req["kind"], "request")
        self.assertEqual(req["state"], "proposed")
        # drafts
        d = self.org.add_draft(p["id"], "New desc")
        self.org.save_draft_as_description(p["id"], d["id"])
        self.assertEqual(self.org.snapshot()["projects"][p["id"]]["description"], "New desc")

if __name__ == "__main__":
    unittest.main()
